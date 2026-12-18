// SPDX-License-Identifier: GPL-2.0-only
/* Experimental object cache for Linux. */
#include <linux/delay.h>
#include <linux/fs.h>
#include <linux/fs_context.h>
#include <linux/fs_parser.h>
#include <linux/highmem.h>
#include <linux/list_lru.h>
#include <linux/memcontrol.h>
#include <linux/oom.h>
#include <linux/swap.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/namei.h>
#include <linux/pagemap.h>
#include <linux/seq_file.h>
#include <linux/shrinker.h>
#include <linux/sizes.h>
#include <linux/slab.h>
#include <linux/statfs.h>
#include <linux/uio.h>
#include <linux/xattr.h>

#include "compat.h"

/* File lengths include holes. Resident counters use base pages. */
struct cache_stats {
	u64 files, bytes, idle_bytes, control_files;
	u64 idle_resident_pages, evicted_pages, xattr_bytes;
	u64 hits, misses, scans, evictions, evicted_bytes, replacements;
	u64 quota_evictions, quota_failures, reaped, oom_evictions, second_chances;
};

struct cache {
	struct shrinker *shrinker;
	struct notifier_block oom_nb;
	bool oom_registered;
	struct inode *root; /* excluded from the directory limit */
	spinlock_t lock; /* both lists, object state, counters and quotas */
	struct mutex reclaim_lock; /* serialize competing quota scans */
	struct list_lru pressure; /* reclaim by allocating cgroup and node */
	struct list_head lru; /* quota eviction across the whole mount */
	u64 idle_reserved_pages;
	struct list_head staging;
	unsigned long staged;
	char suffix[NAME_MAX + 1];
	bool stage_rename, lockfiles;
	unsigned long count;
	struct cache_stats stats;
	u64 max_pages, used_pages, max_files, used_files, max_dirs, dirs;
};

struct cache_attr {
	struct list_head link;
	size_t size;
	char data[]; /* name including user. and NUL, then value */
};

static struct kmem_cache *object_cache;

struct object {
	struct list_head idle;
	struct list_head pressure;
	struct dentry *name; /* pinned by create or simple_link */
	struct pid *creator; /* named builder only */
	struct list_head attrs; /* c->lock protects bounded user metadata */
	unsigned int opens, xattr_bytes;
	bool referenced; /* opened since its last second chance; c->lock */
	atomic_t build_error; /* first failure, shared by all open descriptions */
	u64 size, pages;
	unsigned long resident; /* sampled on each transition to idle */
	enum { BUILDING, PUBLISHED, EVICTED, CONTROL } state;
};

static bool cache_staging(const struct cache *c)
{
	return c->stage_rename || c->suffix[0];
}

static bool cache_writable(const struct object *obj)
{
	return obj->state == BUILDING || obj->state == CONTROL;
}

/* Caller holds c->lock. Published objects have a fixed length. */
static void cache_idle(struct cache *c, struct object *obj, struct inode *inode)
{
	/* Reading a sparse hole can populate it even after publication. */
	obj->resident = READ_ONCE(inode->i_mapping->nrpages);
	c->stats.idle_resident_pages += obj->resident;
	list_add_tail(&obj->idle, &c->lru);
	list_lru_add_obj(&c->pressure, &obj->pressure);
	c->count++;
	c->idle_reserved_pages += obj->pages;
	c->stats.idle_bytes += obj->size;
}

static void cache_activate(struct cache *c, struct object *obj)
{
	list_del_init(&obj->idle);
	list_lru_del_obj(&c->pressure, &obj->pressure);
	c->count--;
	c->idle_reserved_pages -= obj->pages;
	c->stats.idle_bytes -= obj->size;
	c->stats.idle_resident_pages -= obj->resident;
}

static int cache_open(struct inode *inode, struct file *file)
{
	struct cache *c = inode->i_sb->s_fs_info;
	struct object *obj = inode->i_private;
	int ret = 0;

	spin_lock(&c->lock);
	if (obj->creator && !(file->f_mode & FMODE_CREATED))
		ret = -ENOENT;
	else if (!cache_writable(obj) && (file->f_mode & FMODE_WRITE))
		ret = -EPERM;
	else {
		/*
		 * Lookup can pin the old version before rename removes its
		 * name. That open is still a hit, but it has no LRU entry.
		 */
		if (!cache_writable(obj) && !obj->creator)
			c->stats.hits++;
		if (obj->state == PUBLISHED) {
			obj->referenced = true;
			if (!obj->opens)
				cache_activate(c, obj);
		}
		if (cache_staging(c))
			file->f_mode |= FMODE_CAN_ODIRECT;
		obj->opens++;
	}
	spin_unlock(&c->lock);
	return ret;
}

/* VMAs and duplicated descriptors keep the struct file alive. */
static int cache_release(struct inode *inode, struct file *file)
{
	struct cache *c = inode->i_sb->s_fs_info;
	struct object *obj = inode->i_private;

	spin_lock(&c->lock);
	if (--obj->opens == 0 && obj->state == PUBLISHED)
		cache_idle(c, obj, inode);
	spin_unlock(&c->lock);
	return 0;
}

/* A NULL object requests a new file slot. Otherwise the builder's inode
 * lock stabilizes its existing reservation throughout growth or rollback.
 */
static int cache_reserve(struct cache *c, struct object *obj, u64 pages,
			 struct inode *held);

/* Reserve sparse holes too. A shared mapping can populate them later. */
static int cache_charge(struct inode *inode, loff_t length)
{
	struct cache *c = inode->i_sb->s_fs_info;
	struct object *obj = inode->i_private;
	u64 pages = DIV_ROUND_UP((u64)length, PAGE_SIZE);

	if (!c->max_pages || pages == obj->pages)
		return 0;
	return cache_reserve(c, obj, pages, NULL);
}

/*
 * A shared write fault can run concurrently with a buffered write, even
 * while the latter is copying from userspace under the inode lock. Never
 * acquire that lock here. Keep the first failure until inode destruction.
 */
static void cache_record_error(struct object *obj, int err)
{
	/* A control file has no publication step. A failed heartbeat write
	 * must not permanently poison the shared lock inode.
	 */
	if (READ_ONCE(obj->state) == CONTROL)
		return;
	if (err == -ENOMEM || err == -ENOSPC || err == -EIO)
		atomic_cmpxchg(&obj->build_error, 0, err);
}

static int cache_flush(struct file *file, fl_owner_t id)
{
	struct object *obj = file_inode(file)->i_private;

	return atomic_read(&obj->build_error);
}

static int cache_fsync(struct file *file, loff_t start, loff_t end, int datasync)
{
	struct inode *inode = file_inode(file);
	struct object *obj = inode->i_private;
	int err;

	inode_lock_shared(inode);
	err = atomic_read(&obj->build_error);
	inode_unlock_shared(inode);
	return err;
}

/*
 * Like tmpfs, accept O_DIRECT for cache clients. The page cache is the
 * storage itself. Never enter the generic block-device direct I/O paths.
 */
static ssize_t cache_read(struct kiocb *iocb, struct iov_iter *to)
{
	return filemap_read(iocb, to, 0);
}

/* Both vfs_link and vfs_rename hold the same inode lock. */
static ssize_t cache_write(struct kiocb *iocb, struct iov_iter *from)
{
	struct inode *inode = file_inode(iocb->ki_filp);
	struct object *obj = inode->i_private;
	size_t requested = iov_iter_count(from);
	ssize_t ret = -EPERM;

	inode_lock(inode);
	if (!cache_writable(obj))
		goto out;
	ret = atomic_read(&obj->build_error);
	if (ret)
		goto out;
	iocb->ki_flags &= ~IOCB_DIRECT;
	ret = generic_write_checks(iocb, from);
	if (ret > 0) {
		loff_t end = iocb->ki_pos + ret;

		if (end > i_size_read(inode) && cache_charge(inode, end)) {
			ret = -ENOSPC;
			goto record;
		}
		ret = __generic_file_write_iter(iocb, from);
		if (end > i_size_read(inode)) {
			/* A fault can leave a partially allocated final folio. */
			truncate_pagecache(inode, i_size_read(inode));
			cache_charge(inode, i_size_read(inode));
		}
	}
record:
	if (ret < 0)
		cache_record_error(obj, ret);
	else if (ret < requested)
		/* Preserve the short count. Some failures lose their errno. */
		cache_record_error(obj, -EIO);
out:
	inode_unlock(inode);
	return ret;
}

static int cache_setattr(struct mnt_idmap *idmap, struct dentry *d,
			 struct iattr *attr)
{
	struct inode *inode = d_inode(d);
	struct object *obj = inode->i_private;
	int ret;

	if (!cache_writable(obj)) {
		struct cache *c = inode->i_sb->s_fs_info;
		unsigned int times = ATTR_ATIME | ATTR_MTIME | ATTR_CTIME | ATTR_TOUCH |
				     ATTR_ATIME_SET | ATTR_MTIME_SET | ATTR_TIMES_SET;

		/* Some cache clients touch a hit to record recency. */
		if (obj->state == PUBLISHED && cache_staging(c) &&
		    !(attr->ia_valid & ~times))
			return simple_setattr(idmap, d, attr);
		return -EPERM;
	}
	if (obj->creator && obj->creator != task_tgid(current))
		return -EPERM;
	if (!(attr->ia_valid & ATTR_SIZE))
		return simple_setattr(idmap, d, attr);
	ret = atomic_read(&obj->build_error);
	if (ret)
		return ret;
	if (attr->ia_size > i_size_read(inode)) {
		ret = cache_charge(inode, attr->ia_size);
		if (ret) {
			cache_record_error(obj, ret);
			return ret;
		}
	}
	ret = simple_setattr(idmap, d, attr);
	cache_charge(inode, i_size_read(inode));
	if (ret)
		cache_record_error(obj, ret);
	return ret;
}

/*
 * user.* metadata follows the cache object across rename until eviction.
 * Bound the aggregate storage (including list nodes) per object.
 */
#define CACHE_ATTR_LIMIT SZ_16K

static int cache_getxattr(const struct xattr_handler *handler, struct dentry *d,
			  struct inode *inode, const char *suffix, void *buf, size_t size)
{
	const char *name = xattr_full_name(handler, suffix);
	struct cache *c = inode->i_sb->s_fs_info;
	struct object *obj = inode->i_private;
	struct cache_attr *attr;
	int ret = -ENODATA;

	if (!obj)
		return -EOPNOTSUPP;
	spin_lock(&c->lock);
	list_for_each_entry(attr, &obj->attrs, link) {
		if (strcmp(attr->data, name))
			continue;
		ret = attr->size;
		if (buf && size < attr->size)
			ret = -ERANGE;
		else if (buf)
			memcpy(buf, attr->data + strlen(name) + 1, attr->size);
		break;
	}
	spin_unlock(&c->lock);
	return ret;
}

static ssize_t cache_listxattr(struct dentry *d, char *buf, size_t size)
{
	struct inode *inode = d_inode(d);
	struct cache *c = inode->i_sb->s_fs_info;
	struct object *obj = inode->i_private;
	struct cache_attr *attr;
	ssize_t used = 0;

	spin_lock(&c->lock);
	list_for_each_entry(attr, &obj->attrs, link) {
		size_t len = strlen(attr->data) + 1;

		if (buf && used + len > size) {
			used = -ERANGE;
			break;
		}
		if (buf)
			memcpy(buf + used, attr->data, len);
		used += len;
	}
	spin_unlock(&c->lock);
	return used;
}

/* The VFS serializes metadata changes and publication on the inode. */
static int cache_setxattr(const struct xattr_handler *handler, struct mnt_idmap *idmap,
			  struct dentry *d, struct inode *inode, const char *suffix,
			  const void *buf, size_t size, int flags)
{
	const char *name = xattr_full_name(handler, suffix);
	struct cache *c = inode->i_sb->s_fs_info;
	struct object *obj = inode->i_private;
	struct cache_attr *a, *old = NULL, *new = NULL;
	size_t total = 0, len = strlen(name) + 1;

	if (!obj || obj->state != BUILDING ||
	    (obj->creator && obj->creator != task_tgid(current)))
		return -EPERM;
	list_for_each_entry(a, &obj->attrs, link) {
		if (!strcmp(a->data, name))
			old = a;
		else
			total += struct_size(a, data, strlen(a->data) + 1 + a->size);
	}
	if (old && (flags & XATTR_CREATE))
		return -EEXIST;
	if (!old && (!buf || (flags & XATTR_REPLACE)))
		return -ENODATA;
	if (buf) {
		if (total + struct_size(new, data, len + size) > CACHE_ATTR_LIMIT)
			return -E2BIG;
		new = kmalloc(struct_size(new, data, len + size), GFP_KERNEL_ACCOUNT);
		if (!new)
			return -ENOMEM;
		new->size = size;
		memcpy(new->data, name, len);
		memcpy(new->data + len, buf, size);
	}
	spin_lock(&c->lock);
	c->stats.xattr_bytes -= obj->xattr_bytes;
	if (old) {
		obj->xattr_bytes -= ksize(old);
		list_del(&old->link);
	}
	if (new) {
		obj->xattr_bytes += ksize(new);
		list_add(&new->link, &obj->attrs);
	}
	c->stats.xattr_bytes += obj->xattr_bytes;
	spin_unlock(&c->lock);
	kfree(old);
	return 0;
}

static const struct xattr_handler cache_user_attr = {
	.prefix = XATTR_USER_PREFIX,
	.get = cache_getxattr,
	.set = cache_setxattr,
};

static const struct xattr_handler * const cache_xattrs[] = {
	&cache_user_attr,
	NULL,
};

static const struct inode_operations object_iops = {
	.getattr = simple_getattr,
	.listxattr = cache_listxattr,
	.setattr = cache_setattr,
};

/* Only installed for shared mappings which can become writable. */
static vm_fault_t cache_fault(struct vm_fault *vmf)
{
	vm_fault_t ret = filemap_fault(vmf);
	struct object *obj;

	/*
	 * RETRY can drop the fault lock. Only access the VMA on a terminal
	 * error. A failed read is independent of the builder's write status.
	 */
	if (likely(!(ret & VM_FAULT_ERROR)) || !(vmf->flags & FAULT_FLAG_WRITE))
		return ret;

	obj = file_inode(vmf->vma->vm_file)->i_private;
	if (ret & VM_FAULT_OOM) {
		/*
		 * Signal a failed userspace store. Keep the original result
		 * for kernel callers such as MADV_POPULATE_WRITE, which can
		 * report ENOMEM directly to the application.
		 */
		cache_record_error(obj, -ENOMEM);
		return (vmf->flags & FAULT_FLAG_USER) ? VM_FAULT_SIGBUS : ret;
	}
	cache_record_error(obj, -EIO);
	return ret;
}

static const struct vm_operations_struct cache_shared_vm_ops = {
	.fault = cache_fault,
	.map_pages = filemap_map_pages,
	.page_mkwrite = filemap_page_mkwrite,
};

static int cache_mmap(struct file *file, struct vm_area_struct *vma)
{
	int ret = generic_file_mmap(file, vma);

	if (!ret && vma_is_shared_maywrite(vma))
		vma->vm_ops = &cache_shared_vm_ops;
	return ret;
}

static const struct file_operations object_fops = {
	.owner = THIS_MODULE,
	.open = cache_open,
	.flush = cache_flush,
	.release = cache_release,
	.read_iter = cache_read,
	.write_iter = cache_write,
	.llseek = generic_file_llseek,
	.mmap = cache_mmap,
	.splice_read = filemap_splice_read,
	.fsync = cache_fsync,
};

/*
 * A large write can fill several base pages in one folio. This amortizes
 * page-cache lookups and references on later reads. Keep ram_aops for
 * zero-fill, dirtying and write_end, including short-copy handling.
 */
static struct address_space_operations cache_aops __ro_after_init;

static int cache_write_begin(cache_write_context *ctx, struct address_space *mapping,
			     loff_t pos, unsigned int len, struct folio **out,
			     void **fsdata)
{
	struct folio *folio;
	size_t offset, size;
	fgf_t flags = FGP_WRITEBEGIN | fgf_set_order(len);

	folio = __filemap_get_folio(mapping, pos >> PAGE_SHIFT, flags,
				    mapping_gfp_mask(mapping));
	if (IS_ERR(folio)) {
		/* generic_perform_write returns only a count after any progress.
		 * Save the allocation error here, before that information is lost.
		 */
		cache_record_error(mapping->host->i_private, PTR_ERR(folio));
		return PTR_ERR(folio);
	}

	/* A pre-existing folio or allocation fallback can be smaller than
	 * requested. Match generic_perform_write's actual copy boundary.
	 */
	size = folio_size(folio);
	offset = offset_in_folio(folio, pos);
	len = min_t(size_t, len, size - offset);
	if (!folio_test_uptodate(folio) && len != size)
		folio_zero_segments(folio, 0, offset, offset + len, size);
	*out = folio;
	return 0;
}

static struct inode *cache_new_inode(struct mnt_idmap *idmap, struct inode *dir,
				     umode_t mode, bool named)
{
	struct cache *c = dir->i_sb->s_fs_info;
	struct inode *inode = new_inode(dir->i_sb);
	struct object *obj;

	if (!inode)
		return ERR_PTR(-ENOMEM);
	/* Preallocate the memcg sublist before any non-sleeping LRU update. */
	obj = kmem_cache_alloc_lru(object_cache, &c->pressure,
				   GFP_KERNEL | __GFP_ZERO | __GFP_RETRY_MAYFAIL);
	if (!obj) {
		iput(inode);
		return ERR_PTR(-ENOMEM);
	}
	/* On Linux 6.12 only ->create holds the parent, not ->tmpfile. */
	if (c->max_files && cache_reserve(c, NULL, 0, named ? dir : NULL)) {
		kmem_cache_free(object_cache, obj);
		iput(inode);
		return ERR_PTR(-ENOSPC);
	}
	INIT_LIST_HEAD(&obj->idle);
	INIT_LIST_HEAD(&obj->pressure);
	INIT_LIST_HEAD(&obj->attrs);
	inode->i_private = obj;
	inode->i_ino = get_next_ino();
	inode_init_owner(idmap, inode, dir, mode);
	simple_inode_init_ts(inode);
	inode->i_op = &object_iops;
	inode->i_fop = &object_fops;
	inode->i_mapping->a_ops = &cache_aops;
	mapping_set_folio_order_range(inode->i_mapping, 0, get_order(SZ_64K));
	/*
	 * Prefer failing a cache fill to provoking OOM for a data page, but
	 * keep reclaiming while it makes progress. __GFP_NORETRY gave up after
	 * one direct reclaim pass and failed fills with plenty reclaimable
	 * whenever a fast writer outran kswapd.
	 */
	mapping_set_gfp_mask(inode->i_mapping, GFP_HIGHUSER | __GFP_RETRY_MAYFAIL |
			     __GFP_NOWARN);
	mapping_set_unevictable(inode->i_mapping);
	return inode;
}

static int cache_tmpfile(struct mnt_idmap *idmap, struct inode *dir,
			 struct file *file, umode_t mode)
{
	struct inode *inode = cache_new_inode(idmap, dir, mode, false);

	if (IS_ERR(inode))
		return PTR_ERR(inode);
	d_tmpfile(file, inode);
	return finish_open_simple(file, 0);
}

static bool cache_ends_with(const struct qstr *name, const char *suffix)
{
	size_t len = strlen(suffix);

	return name->len >= len && !memcmp(name->name + name->len - len, suffix, len);
}

/* These are coordination files, never cache entries or publication targets. */
static bool cache_control(const struct cache *c, const struct qstr *name)
{
	return c->lockfiles && (cache_ends_with(name, ".lock") ||
				cache_ends_with(name, ".alive") ||
				!strcmp(name->name, "CACHEDIR.TAG"));
}

static bool cache_temporary(struct cache *c, const char *name, size_t len)
{
	size_t i, n = strlen(c->suffix);

	if (!n || len < n)
		return false;
	name += len - n;
	for (i = 0; i < n; i++)
		if (c->suffix[i] != '?' && c->suffix[i] != name[i])
			return false;
	return true;
}

/*
 * A folio holds references we cannot account for. Every reference beyond the
 * page cache, page tables and our own lookup might belong to a device or an
 * O_DIRECT read that will store into the folio later. GUP pins (block
 * O_DIRECT, io_uring, RDMA) and plain GUP references (NFS and Ceph direct
 * I/O) both survive munmap. Readers, pipes and per-CPU LRU batches also hold
 * references. Copying for them is harmless, so no attempt is made to tell
 * them apart.
 */
static bool cache_folio_shared(struct folio *folio)
{
	return folio_maybe_dma_pinned(folio) ||
	       folio_ref_count(folio) != folio_expected_ref_count(folio) + 1;
}

/*
 * Give the mapping a private copy of a folio that others may still write.
 * The old folio leaves the page cache, so a late write lands only there.
 * Called with the folio locked and its mapping verified.
 */
static int cache_replace_folio(struct address_space *mapping, struct folio *old)
{
	long nr = folio_nr_pages(old);
	struct folio *new;

	new = folio_alloc(mapping_gfp_mask(mapping),
			  folio_order(old));
	if (!new)
		return -ENOMEM;
	/* Read-only PTEs would keep reaching the old folio. */
	if (folio_mapped(old))
		unmap_mapping_range(mapping, folio_pos(old), folio_size(old), 0);
	folio_copy(new, old);
	folio_mark_uptodate(new);
	__folio_set_locked(new);
	folio_cancel_dirty(old);
	/* This moves one page cache reference; the page cache holds nr. */
	replace_page_cache_folio(old, new);
	if (nr > 1) {
		folio_ref_add(new, nr - 1);
		folio_put_refs(old, nr - 1);
	}
	folio_mark_dirty(new);
	folio_add_lru(new);
	folio_unlock(new);
	folio_put(new);
	return 0;
}

/*
 * Make publication a snapshot. Writable VMAs are already denied and the
 * caller holds the inode lock, so no new writer can reach a folio. Writers
 * that took a reference earlier keep the old folio, which nothing else can
 * find. A write still in flight may or may not appear in the snapshot, but
 * it can never change the object after publication.
 */
static int cache_snapshot(struct address_space *mapping)
{
	struct folio_batch fbatch;
	pgoff_t index = 0;
	unsigned int i;
	int ret = 0;

	folio_batch_init(&fbatch);
	while (!ret && filemap_get_folios(mapping, &index, ULONG_MAX, &fbatch)) {
		for (i = 0; i < folio_batch_count(&fbatch) && !ret; i++) {
			struct folio *folio = fbatch.folios[i];

			if (!cache_folio_shared(folio))
				continue;
			folio_lock(folio);
			if (folio->mapping == mapping)
				ret = cache_replace_folio(mapping, folio);
			folio_unlock(folio);
		}
		folio_batch_release(&fbatch);
		cond_resched();
	}
	return ret;
}

static int cache_seal(struct inode *inode)
{
	struct object *obj = inode->i_private;
	int ret, err;

	if (obj->state != BUILDING)
		return -EPERM;
	/*
	 * Exclude shared writers before sampling the error. A last store
	 * could fault and its VMA disappear just before we deny new maps.
	 */
	ret = mapping_deny_writable(inode->i_mapping);
	err = atomic_read(&obj->build_error);
	if (err && !ret)
		mapping_allow_writable(inode->i_mapping);
	if (err || ret)
		return err ?: ret;
	/*
	 * New writable GUP references need a writable shared VMA, which is now
	 * denied. GUP holds the mmap lock while it takes them and munmap waits
	 * for it, so every reference from an earlier VMA is already counted.
	 */
	ret = cache_snapshot(inode->i_mapping);
	if (ret)
		mapping_allow_writable(inode->i_mapping);
	return ret;
}

/* Caller holds c->lock and the parent inode lock. */
static void cache_publish(struct cache *c, struct inode *inode, struct dentry *dst)
{
	struct object *obj = inode->i_private;

	obj->name = dst;
	obj->size = i_size_read(inode);
	c->stats.files++;
	c->stats.bytes += obj->size;
	obj->state = PUBLISHED;
	/* Both link and rename can publish a file with no open readers. */
	if (!obj->opens)
		cache_idle(c, obj, inode);
}

static int cache_link(struct dentry *src, struct inode *dir, struct dentry *dst)
{
	struct cache *c = dir->i_sb->s_fs_info;
	struct inode *inode = d_inode(src);
	int ret;

	/* Only unnamed builders can publish via linkat. */
	if (inode->i_nlink)
		return -EMLINK;
	if (cache_control(c, &dst->d_name) ||
	    cache_temporary(c, dst->d_name.name, dst->d_name.len))
		return -EPERM;
	ret = cache_seal(inode);
	if (ret)
		return ret;
	spin_lock(&c->lock);
	cache_publish(c, inode, dst);
	spin_unlock(&c->lock);
	simple_link(src, dir, dst);
	/*
	 * vfs_link can pass a hashed negative dentry. rmdir or unlink can
	 * leave one after d_delete, until its final dput. Hashing it again
	 * would corrupt the dcache hash chain.
	 */
	if (d_unhashed(dst))
		d_rehash(dst);
	return 0;
}

/* Caller holds the actual parent inode lock and c->lock. */
static void cache_forget(struct cache *c, struct object *obj)
{
	if (obj->state == PUBLISHED) {
		if (!obj->opens)
			cache_activate(c, obj);
		c->stats.files--;
		c->stats.bytes -= obj->size;
	} else {
		list_del_init(&obj->idle);
		list_lru_del_obj(&c->pressure, &obj->pressure);
		c->staged--;
	}
	obj->state = EVICTED;
	obj->name = NULL;
}

static int cache_unlink(struct inode *dir, struct dentry *d)
{
	struct cache *c = dir->i_sb->s_fs_info;
	struct object *obj = d_inode(d)->i_private;

	/* Unlinked control files remain usable through existing descriptors. */
	spin_lock(&c->lock);
	if (obj->state != CONTROL)
		cache_forget(c, obj);
	spin_unlock(&c->lock);
	return simple_unlink(dir, d);
}

enum reclaim_result { CACHE_SKIPPED, CACHE_REMOVED, CACHE_BUSY };
enum reclaim_reason { VM_SCAN, REAP_STAGE, FILE_LIMIT, PAGE_LIMIT, OOM_NOTIFY };

/*
 * Eviction order is least recently released, with one second chance for
 * objects opened again since they were published or last passed over, like
 * the dentry and inode caches. A run of files that are written once and
 * never reopened then evicts other such files before it reaches the ones
 * still in use. Each pick passes over at most CACHE_PASSES referenced
 * objects, clearing their bits, to bound the time spent under the locks.
 */
#define CACHE_PASSES 64

/*
 * c->lock nests outside the list_lru lock. Rotate candidates while both
 * locks are held. The caller pins the name before dropping c->lock. No
 * allocation, inode locking or eviction can happen in this callback.
 */
struct cache_pick_state {
	struct cache *c;
	struct object *victim;
	unsigned long budget;
	unsigned int passes;
};

static enum lru_status cache_pick(struct list_head *item, struct list_lru_one *list,
				  CACHE_LRU_LOCK_ARG void *arg)
{
	struct cache_pick_state *st = arg;
	struct object *obj = list_entry(item, struct object, pressure);

	if (obj->referenced && st->passes < CACHE_PASSES) {
		obj->referenced = false;
		st->passes++;
		st->c->stats.second_chances++;
		return LRU_ROTATE;
	}
	st->victim = obj;
	/*
	 * LRU_STOP requires different lock ownership on 6.12 and 6.18.
	 * Exhaust the walk budget so the walker rotates this candidate
	 * and drops its own lock before we try to remove the object.
	 */
	st->budget = 0;
	return LRU_ROTATE;
}

/*
 * Select from the requested list, pin the dentry, then drop c->lock before
 * taking any inode lock. VFS operations acquire those locks in the opposite
 * order. Recheck membership, parent and references after trylock, since
 * rename, replacement or open could have won the race.
 *
 * Reuse a caller-held parent lock. Only quota scans can cross to another
 * directory while holding one, and they must never wait on its inode lock.
 */
static enum reclaim_result cache_reclaim_one(struct cache *c, bool staged,
					     struct inode *held, enum reclaim_reason reason,
					     struct shrink_control *sc, unsigned long *pages)
{
	struct list_head *head = staged ? &c->staging : &c->lru;
	struct dentry *d, *parent;
	struct inode *dir;
	struct object *obj;
	enum reclaim_result result = CACHE_SKIPPED;

	spin_lock(&c->lock);
	if (sc) {
		struct cache_pick_state st = { .c = c, .budget = CACHE_PASSES + 1 };

		list_lru_walk_one(&c->pressure, sc->nid, sc->memcg,
				  cache_pick, &st, &st.budget);
		/*
		 * A walk does not revisit what it rotated. If it reached the end
		 * of a short list, everything left was passed over once and is
		 * now eligible.
		 */
		if (!st.victim && st.passes && st.budget) {
			st.budget = CACHE_PASSES + 1;
			list_lru_walk_one(&c->pressure, sc->nid, sc->memcg,
					  cache_pick, &st, &st.budget);
		}
		obj = st.victim;
		if (obj)
			staged = obj->state == BUILDING;
	} else {
		int passes = 0;

		while ((obj = list_first_entry_or_null(head, struct object, idle))) {
			list_move_tail(&obj->idle, head);
			if (!obj->referenced || passes++ == CACHE_PASSES)
				break;
			obj->referenced = false;
			c->stats.second_chances++;
		}
	}
	if (!obj) {
		spin_unlock(&c->lock);
		return CACHE_SKIPPED;
	}
	if ((staged && pid_has_task(obj->creator, PIDTYPE_TGID)) ||
	    (reason == PAGE_LIMIT && !obj->pages)) {
		spin_unlock(&c->lock);
		return CACHE_SKIPPED;
	}
	d = dget(obj->name);
	spin_unlock(&c->lock);

	parent = dget_parent(d);
	dir = d_inode(parent);
	if (dir != held) {
		if (reason == REAP_STAGE)
			goto out;
		if (!inode_trylock(dir)) {
			result = CACHE_BUSY;
			goto out;
		}
	}

	spin_lock(&c->lock);
	spin_lock(&d->d_lock);
	/* Only the namespace pin and our own reference may remain. */
	if (d->d_parent == parent && !d_unhashed(d) && d_count(d) == 2 &&
	    obj->name == d && !obj->opens &&
	    obj->state == (staged ? BUILDING : PUBLISHED)) {
		__d_drop(d);
		cache_forget(c, obj);
		if (!staged) {
			c->stats.evictions++;
			c->stats.evicted_bytes += obj->size;
			c->stats.evicted_pages += obj->resident;
			if (reason == OOM_NOTIFY)
				c->stats.oom_evictions++;
			else if (reason != VM_SCAN)
				c->stats.quota_evictions++;
		} else {
			c->stats.reaped++;
		}
		result = CACHE_REMOVED;
	}
	spin_unlock(&d->d_lock);
	spin_unlock(&c->lock);
	if (result == CACHE_REMOVED) {
		/* Published mappings are immutable, so this is stable. */
		if (pages)
			*pages = READ_ONCE(d_inode(d)->i_mapping->nrpages);
		simple_unlink(dir, d);
	}
	if (dir != held)
		inode_unlock(dir);
out:
	dput(d);
	dput(parent);
	return result;
}

/* Called with c->lock. Check and charge in one critical section. */
static bool cache_try_reserve(struct cache *c, struct object *obj, u64 pages)
{
	if (!obj) {
		if (c->used_files >= c->max_files)
			return false;
		c->used_files++;
	} else {
		if (pages > c->max_pages - c->used_pages + obj->pages)
			return false;
		c->used_pages = c->used_pages - obj->pages + pages;
		obj->pages = pages;
	}
	return true;
}

static int cache_reserve(struct cache *c, struct object *obj, u64 pages,
			 struct inode *held)
{
	enum reclaim_reason reason = obj ? PAGE_LIMIT : FILE_LIMIT;
	unsigned long stages, files;
	bool busy, retried = false;
	int ret = 0;

	spin_lock(&c->lock);
	if (cache_try_reserve(c, obj, pages)) {
		spin_unlock(&c->lock);
		return 0;
	}
	if (obj && pages > c->max_pages) {
		c->stats.quota_failures++;
		spin_unlock(&c->lock);
		return -ENOSPC;
	}
	spin_unlock(&c->lock);

	/*
	 * Bound each pass by the initial counts, even with concurrent refills.
	 * Only the slow path serializes. Never hold the spinlock over dput:
	 * only final inode eviction actually returns a victim's reservation.
	 */
retry:
	busy = false;
	mutex_lock(&c->reclaim_lock);
	spin_lock(&c->lock);
	stages = c->staged;
	files = c->count;
	while (!cache_try_reserve(c, obj, pages)) {
		bool staged = stages != 0;

		if (staged) {
			stages--;
		} else if (files && (!obj || pages <= c->max_pages - c->used_pages +
						      obj->pages + c->idle_reserved_pages)) {
			files--;
		} else {
			/*
			 * A listing can lock the parent of every candidate.
			 * Back off once without a directory or cache lock.
			 * Never delay ->create with its parent held.
			 */
			if (!files && busy && !held && !retried) {
				spin_unlock(&c->lock);
				mutex_unlock(&c->reclaim_lock);
				retried = true;
				usleep_range(50, 100);
				goto retry;
			}
			c->stats.quota_failures++;
			ret = -ENOSPC;
			break;
		}
		spin_unlock(&c->lock);
		if (cache_reclaim_one(c, staged, held, reason, NULL, NULL) == CACHE_BUSY)
			busy = true;
		cond_resched();
		spin_lock(&c->lock);
	}
	spin_unlock(&c->lock);
	mutex_unlock(&c->reclaim_lock);
	return ret;
}

static void cache_reap(struct cache *c, struct inode *dir, unsigned long limit)
{
	limit = min(limit, READ_ONCE(c->staged));
	while (limit--) {
		cache_reclaim_one(c, true, dir, REAP_STAGE, NULL, NULL);
		cond_resched();
	}
}

static void cache_attach(struct inode *dir, struct dentry *d, struct inode *inode,
			 bool control)
{
	struct cache *c = dir->i_sb->s_fs_info;
	struct object *obj = inode->i_private;

	dget(d);
	if (control) {
		/* A closed lock name must not disappear between lock attempts. */
		obj->state = CONTROL;
		spin_lock(&c->lock);
		c->stats.control_files++;
		spin_unlock(&c->lock);
	} else {
		obj->creator = get_pid(task_tgid(current));
		obj->name = d;
		spin_lock(&c->lock);
		list_add_tail(&obj->idle, &c->staging);
		list_lru_add_obj(&c->pressure, &obj->pressure);
		c->staged++;
		spin_unlock(&c->lock);
	}
	d_instantiate(d, inode);
	if (d_unhashed(d))
		d_rehash(d);
	inode_set_mtime_to_ts(dir, inode_set_ctime_current(dir));
}

/* Some clients acquire locks by creating a symlink with an owner token. */
static int cache_symlink(struct mnt_idmap *idmap, struct inode *dir,
			 struct dentry *d, const char *token)
{
	struct cache *c = dir->i_sb->s_fs_info;
	struct inode *inode;
	int ret;

	if (!c->lockfiles || !cache_ends_with(&d->d_name, ".lock") ||
	    strchr(token, '/') || !strcmp(token, ".") || !strcmp(token, "..") ||
	    strlen(token) > NAME_MAX)
		return -EPERM;
	inode = cache_new_inode(idmap, dir, S_IFLNK | 0777, true);
	if (IS_ERR(inode))
		return PTR_ERR(inode);
	inode->i_op = &page_symlink_inode_operations;
	inode->i_fop = NULL;
	inode_nohighmem(inode);
	ret = c->max_pages ? cache_reserve(c, inode->i_private, 1, dir) : 0;
	if (!ret)
		ret = page_symlink(inode, token, strlen(token) + 1);
	if (ret) {
		iput(inode);
		return ret;
	}
	cache_attach(dir, d, inode, true);
	return 0;
}

static int cache_create(struct mnt_idmap *idmap, struct inode *dir,
			struct dentry *d, umode_t mode, bool excl)
{
	struct cache *c = dir->i_sb->s_fs_info;
	bool control = cache_control(c, &d->d_name);
	struct inode *inode;

	if (!control && !c->stage_rename &&
	    !cache_temporary(c, d->d_name.name, d->d_name.len))
		return -EACCES;
	cache_reap(c, dir, 8);
	inode = cache_new_inode(idmap, dir, mode, true);
	if (IS_ERR(inode))
		return PTR_ERR(inode);
	cache_attach(dir, d, inode, control);
	return 0;
}

static int cache_rename(struct mnt_idmap *idmap, struct inode *dir,
			struct dentry *src, struct inode *new_dir,
			struct dentry *dst, unsigned int flags)
{
	struct cache *c = dir->i_sb->s_fs_info;
	struct inode *inode = d_inode(src);
	struct object *obj = inode->i_private;
	struct inode *victim = d_inode(dst);
	struct pid *creator;
	int ret;

	if (flags & ~RENAME_NOREPLACE)
		return -EINVAL;
	/* VFS locks both parents and excludes ancestry cycles. Directory
	 * moves preserve the dentries used by all descendants on our LRU.
	 */
	if (d_is_dir(src))
		return simple_rename(idmap, dir, src, new_dir, dst, flags);
	/* Never overwrite a lock or another writer's uncommitted stage. */
	if (obj->state == CONTROL || cache_control(c, &dst->d_name) ||
	    cache_temporary(c, dst->d_name.name, dst->d_name.len))
		return -EPERM;
	if (victim) {
		struct object *old = victim->i_private;

		if (old->state != PUBLISHED)
			return -EBUSY;
	}
	creator = obj->creator;
	/* Suffix mode only permits a stage as source. General rename
	 * mode also permits moving an already sealed file.
	 */
	if (c->suffix[0] && !creator)
		return -EPERM;
	if (creator) {
		if (creator != task_tgid(current))
			return -EPERM;
		ret = cache_seal(inode);
		if (ret)
			return ret;
	}
	ret = simple_rename(idmap, dir, src, new_dir, dst, flags);
	if (ret) {
		if (creator)
			mapping_allow_writable(inode->i_mapping);
		return ret;
	}
	/*
	 * d_move preserves the source dentry. A sealed source already
	 * owns its namespace pin, accounting and (if idle) LRU position.
	 */
	spin_lock(&c->lock);
	if (victim) {
		cache_forget(c, victim->i_private);
		c->stats.replacements++;
	}
	if (creator) {
		list_del_init(&obj->idle);
		list_lru_del_obj(&c->pressure, &obj->pressure);
		c->staged--;
		obj->creator = NULL;
		cache_publish(c, inode, src);
	}
	spin_unlock(&c->lock);
	put_pid(creator);
	return 0;
}

struct cache_iterator {
	struct dir_context ctx;
	struct dir_context *out;
	struct cache *cache;
	struct dentry *parent;
};

static bool cache_emit(struct dir_context *ctx, const char *name, int len,
		       loff_t pos, u64 ino, unsigned int type)
{
	struct cache_iterator *it = container_of(ctx, struct cache_iterator, ctx);

	if (type == DT_REG && it->cache->stage_rename && READ_ONCE(it->cache->staged)) {
		/* dcache_readdir holds the directory lock shared. The name
		 * and its publication state remain stable until we return.
		 */
		struct qstr q = QSTR_INIT(name, len);
		struct dentry *d;
		struct object *obj;
		bool hidden;

		/* evictfs uses the standard, case-sensitive dentry hash. */
		q.hash = full_name_hash(it->parent, name, len);
		d = d_lookup(it->parent, &q);
		if (!d)
			return true;
		obj = d_is_positive(d) ? d_inode(d)->i_private : NULL;
		hidden = !obj || obj->state == BUILDING;
		dput(d);
		if (hidden)
			return true;
	} else if (type == DT_REG && cache_temporary(it->cache, name, len)) {
		return true;
	}
	it->out->pos = pos;
	return it->out->actor(it->out, name, len, pos, ino, type);
}

static int cache_iterate(struct file *file, struct dir_context *ctx)
{
	struct cache_iterator it = {
		.ctx = { .actor = cache_emit, .pos = ctx->pos },
		.out = ctx,
		.cache = file_inode(file)->i_sb->s_fs_info,
		.parent = file->f_path.dentry,
	};
	int ret = dcache_readdir(file, &it.ctx);

	ctx->pos = it.ctx.pos;
	return ret;
}

static const struct file_operations cache_dir_fops = {
	.owner = THIS_MODULE,
	.open = dcache_dir_open,
	.release = dcache_dir_close,
	.llseek = dcache_dir_lseek,
	.read = generic_read_dir,
	.iterate_shared = cache_iterate,
	.fsync = noop_fsync,
};

static struct dentry *cache_lookup(struct inode *dir, struct dentry *d,
				   unsigned int flags)
{
	struct cache *c = dir->i_sb->s_fs_info;

	if (d->d_name.len > NAME_MAX)
		return ERR_PTR(-ENAMETOOLONG);
	/* The parent is exclusively locked for creation. Keep the new dentry
	 * unhashed until cache_link so racing opens cannot hit a transient
	 * negative entry and bypass miss accounting.
	 */
	if (flags & (LOOKUP_CREATE | LOOKUP_RENAME_TARGET))
		return NULL;
	if (flags & LOOKUP_OPEN) {
		spin_lock(&c->lock);
		c->stats.misses++;
		spin_unlock(&c->lock);
	}
	return ERR_PTR(-ENOENT);
}

static void cache_init_dir(struct mnt_idmap *idmap, struct inode *dir,
			   struct inode *parent, umode_t mode);

static cache_mkdir_result cache_mkdir(struct mnt_idmap *idmap, struct inode *parent,
		       struct dentry *d, umode_t mode)
{
	struct cache *c = parent->i_sb->s_fs_info;
	struct inode *dir = new_inode(parent->i_sb);

	if (!dir)
		return cache_mkdir_return(-ENOMEM);
	spin_lock(&c->lock);
	if (c->max_dirs && c->dirs >= c->max_dirs) {
		spin_unlock(&c->lock);
		iput(dir);
		return cache_mkdir_return(-ENOSPC);
	}
	c->dirs++;
	spin_unlock(&c->lock);

	cache_init_dir(idmap, dir, parent, mode);
	inc_nlink(parent);
	dget(d); /* simple_rmdir drops the namespace pin */
	d_instantiate(d, dir);
	if (d_unhashed(d))
		d_rehash(d);
	inode_set_mtime_to_ts(parent, inode_set_ctime_current(parent));
	return cache_mkdir_return(0);
}

static int cache_rmdir(struct inode *parent, struct dentry *d)
{
	struct cache *c = parent->i_sb->s_fs_info;

	/* A dead writer's hidden stage should not strand its directory. */
	if (READ_ONCE(c->staged) && !simple_empty(d))
		cache_reap(c, d_inode(d), ULONG_MAX);
	return simple_rmdir(parent, d);
}

static const struct inode_operations dir_iops = {
	.lookup = cache_lookup,
	.rename = cache_rename,
	.mkdir = cache_mkdir,
	.rmdir = cache_rmdir,
	.tmpfile = cache_tmpfile,
	.link = cache_link,
};

static const struct inode_operations staging_dir_iops = {
	.lookup = cache_lookup,
	.mkdir = cache_mkdir,
	.rmdir = cache_rmdir,
	.tmpfile = cache_tmpfile,
	.create = cache_create,
	.symlink = cache_symlink,
	.rename = cache_rename,
	.unlink = cache_unlink,
	.link = cache_link,
};

static void cache_init_dir(struct mnt_idmap *idmap, struct inode *dir,
			   struct inode *parent, umode_t mode)
{
	struct cache *c = dir->i_sb->s_fs_info;

	dir->i_ino = get_next_ino();
	inode_init_owner(idmap, dir, parent, S_IFDIR | mode);
	simple_inode_init_ts(dir);
	dir->i_op = cache_staging(c) ? &staging_dir_iops : &dir_iops;
	dir->i_fop = cache_staging(c) ? &cache_dir_fops : &simple_dir_operations;
	inc_nlink(dir);
}

/*
 * Report and reclaim in pages, not objects. Reclaim sizes each scan from
 * the count and the priority, and calls in batches of SHRINK_BATCH units.
 * Counting objects made one batch of 128 large objects give back far more
 * memory than requested.
 *
 * list_lru only counts entries per memcg and node, so estimate pages with
 * the mount-wide mean resident pages per idle file. Keep a minimum
 * weight of one so empty files and abandoned stages still get scanned.
 */
static unsigned long cache_count(struct shrinker *s, struct shrink_control *sc)
{
	struct cache *c = s->private_data;
	unsigned long items = list_lru_shrink_count(&c->pressure, sc);
	unsigned long idle = READ_ONCE(c->count);
	u64 mean;

	if (!items)
		return SHRINK_EMPTY;
	mean = idle ? DIV64_U64_ROUND_UP(READ_ONCE(c->stats.idle_resident_pages), idle) : 1;
	mean = max_t(u64, 1, mean);
	return items * min_t(u64, mean, ULONG_MAX / items);
}

/*
 * Reclaim on behalf of a memory cgroup limit, rather than for the whole
 * machine. The shrinker cannot see which kind of reclaim called it, but a
 * cgroup limit only triggers reclaim when the group or an ancestor is at its
 * memory.max or memory.high. Global reclaim iterates the same groups while
 * they are well below their limits.
 */
static bool cache_memcg_limited(struct mem_cgroup *memcg)
{
#ifdef CONFIG_MEMCG
	for (; memcg && parent_mem_cgroup(memcg); memcg = parent_mem_cgroup(memcg)) {
		unsigned long usage = page_counter_read(&memcg->memory) + MEMCG_CHARGE_BATCH;

		if (usage >= READ_ONCE(memcg->memory.max) ||
		    usage >= READ_ONCE(memcg->memory.high))
			return true;
	}
#endif
	return false;
}

/*
 * True while no zone of the node has free pages above its high watermark,
 * counting watermark boost and the reserve kept for the highest zone's
 * allocations. This mirrors kswapd's balance test and the allocator's OOM
 * retry check, which accept the node as soon as one eligible zone passes.
 * Pages still on per-CPU free lists are not counted, so this errs towards
 * freeing a little more.
 */
static bool cache_node_short(int nid)
{
	pg_data_t *pgdat = NODE_DATA(nid);
	int i, top = -1;

	for (i = 0; i < MAX_NR_ZONES; i++)
		if (managed_zone(&pgdat->node_zones[i]))
			top = i;
	for (i = 0; i <= top; i++) {
		struct zone *zone = &pgdat->node_zones[i];

		if (managed_zone(zone) &&
		    zone_page_state(zone, NR_FREE_PAGES) >=
		    high_wmark_pages(zone) + zone->lowmem_reserve[top])
			return false;
	}
	return top >= 0;
}

/*
 * Decide when one reclaim pass has taken enough.
 *
 * Memcg limit reclaim never credits shrinker progress, so with no other
 * reclaimable memory it lowers priority to zero and asks for every object.
 * reclaim_state still accumulates what the whole invocation freed, so stop
 * once that covers a batch. The charge path then sees the uncharged margin
 * and retries.
 *
 * Global reclaim resets reclaim_state after each node pass and must restore
 * the node's watermarks within that pass. The allocator's OOM retry check
 * counts only free and LRU pages, never what a shrinker could free. When
 * evictfs freed one batch per pass, a fast allocator stayed below the min
 * watermark and was OOM-killed with gigabytes of idle objects left. So keep
 * freeing while the node is short.
 *
 * Unbounded, global reclaim emptied the cache instead. kswapd lowers its
 * priority while it scans few LRU pages, which is always true when the rest
 * of memory is unevictable or anonymous without swap, and at priority zero
 * asks for every object. Never take more than a 32nd of the idle data in
 * one pass.
 *
 * Direct reclaim stops as soon as the node is balanced, to keep the stall
 * short. kswapd takes the whole 32nd instead. Every reclaim pass scans the
 * file LRU before it calls shrinkers, and when the rest of memory is
 * anonymous or unevictable, that LRU is little more than the text of running
 * programs. Stopping at the high watermark let a steady allocator wake
 * kswapd again within milliseconds, and each wake took more text: clients
 * stalled on major faults for 10-20 ms while gigabytes of idle objects
 * stayed cached. The headroom spaces wakes out.
 */
static bool cache_scan_done(struct cache *c, struct shrink_control *sc)
{
	unsigned long reclaimed, cap;

	if (!current->reclaim_state)
		return false;
	reclaimed = current->reclaim_state->reclaimed;
	if (reclaimed < sc->nr_to_scan)
		return false;
	if (!current_is_kswapd() && cache_memcg_limited(sc->memcg))
		return true;
	cap = max_t(unsigned long, sc->nr_to_scan,
		    READ_ONCE(c->stats.idle_resident_pages) / 32);
	if (reclaimed >= cap)
		return true;
	return !current_is_kswapd() && !cache_node_short(sc->nid);
}

static unsigned long cache_scan(struct shrinker *s, struct shrink_control *sc)
{
	struct cache *c = s->private_data;
	unsigned long budget, i, pages, freed = 0;

	if (!(sc->gfp_mask & __GFP_FS))
		return SHRINK_STOP;
	/*
	 * Decline the batch instead of stopping. SHRINK_STOP defers the unscanned
	 * remainder to the next caller. A run of declined direct-reclaim batches
	 * then reached kswapd as one backlog and evicted nearly the whole cache
	 * in a second.
	 */
	sc->nr_scanned = sc->nr_to_scan;
	if (cache_scan_done(c, sc))
		return 0;

	spin_lock(&c->lock);
	c->stats.scans++;
	spin_unlock(&c->lock);
	/* Visit each candidate at most once per call. */
	budget = list_lru_shrink_count(&c->pressure, sc);
	if (!budget)
		return SHRINK_STOP;
	for (i = 0; i < budget && !cache_scan_done(c, sc) &&
		    (current->reclaim_state || freed < sc->nr_to_scan); i++) {
		pages = 0;
		if (cache_reclaim_one(c, false, NULL, VM_SCAN, sc, &pages) == CACHE_REMOVED) {
			/*
			 * The final dput truncated the mapping. Report the pages
			 * as reclaim progress, like the inode shrinker does, or
			 * reclaim keeps raising pressure and empties the cache.
			 * External references such as pipe buffers can delay a
			 * few of them.
			 */
			mm_account_reclaimed_pages(pages);
			freed += max(pages, 1UL);
		}
		cond_resched();
	}
	return freed;
}

/*
 * Last chance before the OOM killer. The allocator's retry check counts free
 * and LRU pages only, never shrinker memory, and with MGLRU a direct
 * reclaimer stops after the first cgroup that yields a batch of LRU pages.
 * A task outside the cgroups holding evictfs objects could reclaim 32 pages
 * of program text, find the node below its min watermark and go to OOM
 * without ever reaching this shrinker, killing a process while gigabytes of
 * idle objects stayed cached.
 *
 * out_of_memory() runs this chain before choosing a victim and retries the
 * allocation if anything was freed. Free at least a batch, so a stale OOM
 * decision still retries, then continue while any node is short, up to a
 * 32nd of the idle data. Memcg OOM does not run the chain; the shrinker
 * handles memcg limits.
 *
 * Callers hold oom_lock and may be in a GFP_NOFS context. Eviction only
 * trylocks directories, and idle objects have no open files or mappings, so
 * no caller can hold a lock it needs.
 */
static int cache_oom_notify(struct notifier_block *nb, unsigned long unused, void *parm)
{
	struct cache *c = container_of(nb, struct cache, oom_nb);
	unsigned long *freed = parm, done = 0, pages, cap, budget, i;
	int nid;

	spin_lock(&c->lock);
	budget = c->count;
	cap = max_t(unsigned long, SWAP_CLUSTER_MAX, c->stats.idle_resident_pages / 32);
	spin_unlock(&c->lock);
	for (i = 0; i < budget && done < cap; i++) {
		if (done >= SWAP_CLUSTER_MAX) {
			bool short_node = false;

			for_each_online_node(nid)
				short_node |= cache_node_short(nid);
			if (!short_node)
				break;
		}
		pages = 0;
		if (cache_reclaim_one(c, false, NULL, OOM_NOTIFY, NULL, &pages) == CACHE_REMOVED)
			done += max(pages, 1UL);
		cond_resched();
	}
	*freed += done;
	return NOTIFY_OK;
}

static void cache_evict_inode(struct inode *inode)
{
	struct cache *c = inode->i_sb->s_fs_info;
	struct object *obj = inode->i_private;

	truncate_inode_pages_final(inode->i_mapping);
	clear_inode(inode);
	/* Allocation failures can reach eviction before i_mode is initialized. */
	if (inode != c->root &&
	    (inode->i_op == &dir_iops || inode->i_op == &staging_dir_iops)) {
		spin_lock(&c->lock);
		c->dirs--;
		spin_unlock(&c->lock);
	}
	if (obj && (c->max_files || c->max_pages || obj->xattr_bytes || obj->state == CONTROL)) {
		spin_lock(&c->lock);
		if (obj->state == CONTROL)
			c->stats.control_files--;
		c->stats.xattr_bytes -= obj->xattr_bytes;
		c->used_pages -= obj->pages;
		if (c->max_files)
			c->used_files--;
		spin_unlock(&c->lock);
	}
	if (obj) {
		struct cache_attr *a, *next;

		/* Teardown can destroy still-published names after shrinker_free. */
		list_lru_del_obj(&c->pressure, &obj->pressure);
		list_for_each_entry_safe(a, next, &obj->attrs, link)
			kfree(a);
		put_pid(obj->creator);
		kmem_cache_free(object_cache, obj);
	}
}

/* /proc/self/mountstats. Snapshot before formatting into the seq_file. */
static int cache_show_stats(struct seq_file *seq, struct dentry *root)
{
	struct cache *c = root->d_sb->s_fs_info;
	struct cache_stats st;
	unsigned long idle;
	u64 dirs, reserved;

	spin_lock(&c->lock);
	reserved = c->used_pages;
	st = c->stats;
	idle = c->count;
	dirs = c->dirs;
	spin_unlock(&c->lock);
	seq_printf(seq, "\n\tevictfs files=%llu pinned_files=%llu idle_files=%lu"
		   " bytes=%llu pinned_bytes=%llu idle_bytes=%llu"
		   " hits=%llu misses=%llu scans=%llu evictions=%llu evicted_bytes=%llu",
		   st.files, st.files - idle, idle, st.bytes, st.bytes - st.idle_bytes,
		   st.idle_bytes, st.hits, st.misses, st.scans, st.evictions,
		   st.evicted_bytes);
	seq_printf(seq, " dirs=%llu quota_evictions=%llu quota_failures=%llu reaped=%llu"
		   " oom_evictions=%llu second_chances=%llu", dirs, st.quota_evictions,
		   st.quota_failures, st.reaped, st.oom_evictions, st.second_chances);
	seq_printf(seq, " replacements=%llu control_files=%llu",
		   st.replacements, st.control_files);
	seq_printf(seq, " reserved_pages=%llu idle_resident_pages=%llu"
		   " evicted_pages=%llu xattr_bytes=%llu", reserved,
		   st.idle_resident_pages, st.evicted_pages, st.xattr_bytes);
	return 0;
}

static int cache_statfs(struct dentry *root, struct kstatfs *buf)
{
	struct cache *c = root->d_sb->s_fs_info;

	simple_statfs(root, buf);
	spin_lock(&c->lock);
	buf->f_blocks = c->max_pages;
	buf->f_bfree = buf->f_bavail = c->max_pages - c->used_pages;
	buf->f_files = c->max_files;
	buf->f_ffree = c->max_files - c->used_files;
	spin_unlock(&c->lock);
	return 0;
}

enum cache_param {
	Opt_size, Opt_max_files, Opt_max_dirs, Opt_staging, Opt_suffix, Opt_lockfiles,
};

static const struct fs_parameter_spec cache_parameters[] = {
	fsparam_string("size", Opt_size),
	fsparam_string("max_files", Opt_max_files),
	fsparam_string("max_dirs", Opt_max_dirs),
	fsparam_string("staging", Opt_staging),
	fsparam_string("staging_suffix", Opt_suffix),
	fsparam_flag("lockfiles", Opt_lockfiles),
	{}
};

static int cache_set_option(struct fs_context *fc, struct fs_parameter *param)
{
	struct cache *c = fc->s_fs_info;
	struct fs_parse_result result;
	unsigned int shift = 0;
	u64 value;
	int opt;

	opt = fs_parse(fc, cache_parameters, param, &result);
	if (opt < 0)
		return opt;
	switch (opt) {
	case Opt_size:
		if (c->max_pages || !param->size)
			return -EINVAL;
		switch (param->string[param->size - 1]) {
		case 'K': case 'k':
			shift = 10;
			break;
		case 'M': case 'm':
			shift = 20;
			break;
		case 'G': case 'g':
			shift = 30;
			break;
		}
		if (shift)
			param->string[param->size - 1] = '\0';
		if (kstrtou64(param->string, 10, &value) || value > (U64_MAX >> shift))
			return -EINVAL;
		c->max_pages = (value << shift) >> PAGE_SHIFT;
		return c->max_pages ? 0 : -EINVAL;
	case Opt_max_files:
	case Opt_max_dirs:
		if (kstrtou64(param->string, 10, &value) || !value)
			return -EINVAL;
		if (opt == Opt_max_files) {
			if (c->max_files)
				return -EINVAL;
			c->max_files = value;
		} else {
			if (c->max_dirs)
				return -EINVAL;
			c->max_dirs = value;
		}
		return 0;
	case Opt_staging:
		if (cache_staging(c) || strcmp(param->string, "rename"))
			return -EINVAL;
		c->stage_rename = true;
		return 0;
	case Opt_suffix:
		if (cache_staging(c) || !param->size || param->size > NAME_MAX ||
		    strpbrk(param->string, "/,"))
			return -EINVAL;
		strscpy(c->suffix, param->string, sizeof(c->suffix));
		return 0;
	case Opt_lockfiles:
		if (c->lockfiles)
			return -EINVAL;
		c->lockfiles = true;
		return 0;
	default:
		return -EINVAL;
	}
}

static int cache_show_options(struct seq_file *seq, struct dentry *root)
{
	struct cache *c = root->d_sb->s_fs_info;

	if (c->max_pages)
		seq_printf(seq, ",size=%lluk", c->max_pages << (PAGE_SHIFT - 10));
	if (c->max_files)
		seq_printf(seq, ",max_files=%llu", c->max_files);
	if (c->max_dirs)
		seq_printf(seq, ",max_dirs=%llu", c->max_dirs);
	if (c->suffix[0])
		seq_show_option(seq, "staging_suffix", c->suffix);
	if (c->stage_rename)
		seq_puts(seq, ",staging=rename");
	if (c->lockfiles)
		seq_puts(seq, ",lockfiles");
	return 0;
}

/* libmount may send both the previous value and its equivalent on
 * remount (e.g. size=8192k followed by size=8M). Check each individually.
 */
static int cache_parse_param(struct fs_context *fc, struct fs_parameter *param)
{
	struct cache *want = fc->s_fs_info;
	const struct cache *c;
	int ret;

	if (fc->purpose != FS_CONTEXT_FOR_RECONFIGURE)
		return cache_set_option(fc, param);
	c = fc->root->d_sb->s_fs_info;
	memset(want, 0, sizeof(*want));
	ret = cache_set_option(fc, param);
	if (ret)
		return ret;
	if ((want->max_pages && want->max_pages != c->max_pages) ||
	    (want->max_files && want->max_files != c->max_files) ||
	    (want->max_dirs && want->max_dirs != c->max_dirs) ||
	    (want->stage_rename && !c->stage_rename) ||
	    (want->lockfiles && !c->lockfiles) ||
	    (want->suffix[0] && strcmp(want->suffix, c->suffix)))
		return -EINVAL;
	return 0;
}

static int cache_reconfigure(struct fs_context *fc)
{
	return sync_filesystem(fc->root->d_sb);
}

static const struct super_operations cache_ops = {
	.show_options = cache_show_options,
	.show_stats = cache_show_stats,
	.statfs = cache_statfs,
	.drop_inode = cache_drop_inode,
	.evict_inode = cache_evict_inode,
};

static int cache_fill(struct super_block *sb, struct fs_context *fc)
{
	struct cache *c = sb->s_fs_info;
	struct inode *dir;

	sb->s_magic = 0x45564943;
	sb->s_op = &cache_ops;
	sb->s_blocksize = PAGE_SIZE;
	sb->s_blocksize_bits = PAGE_SHIFT;
	sb->s_maxbytes = MAX_LFS_FILESIZE;
	sb->s_time_gran = 1;
	/* Never keep negative dentries. cache_lookup never creates them. */
	cache_set_dentry_ops(sb);
	/* cache_link rejects additional hard links to regular files. */
	sb->s_max_links = UINT_MAX;
	spin_lock_init(&c->lock);
	mutex_init(&c->reclaim_lock);
	INIT_LIST_HEAD(&c->lru);
	INIT_LIST_HEAD(&c->staging);
	if (cache_staging(c))
		sb->s_xattr = cache_xattrs;

	dir = new_inode(sb);
	if (!dir)
		return -ENOMEM;
	c->root = dir;
	cache_init_dir(&nop_mnt_idmap, dir, NULL, 0700);
	sb->s_root = d_make_root(dir);
	if (!sb->s_root)
		return -ENOMEM;
	c->shrinker = shrinker_alloc(SHRINKER_MEMCG_AWARE | SHRINKER_NUMA_AWARE,
				     "evictfs-%s", sb->s_id);
	if (!c->shrinker)
		return -ENOMEM;
	if (list_lru_init_memcg(&c->pressure, c->shrinker))
		return -ENOMEM;
	c->shrinker->private_data = c;
	c->shrinker->count_objects = cache_count;
	c->shrinker->scan_objects = cache_scan;
	shrinker_register(c->shrinker);
	c->oom_nb.notifier_call = cache_oom_notify;
	if (register_oom_notifier(&c->oom_nb))
		return -ENOMEM;
	c->oom_registered = true;
	return 0;
}

static int cache_get_tree(struct fs_context *fc)
{
	struct cache *c = fc->s_fs_info;

	if (c->lockfiles && !c->stage_rename)
		return -EINVAL;
	return get_tree_nodev(fc, cache_fill);
}

/* get_tree_nodev transfers s_fs_info to the superblock on creation. */
static void cache_free_context(struct fs_context *fc)
{
	kfree(fc->s_fs_info);
}

static const struct fs_context_operations cache_context_ops = {
	.free = cache_free_context,
	.parse_param = cache_parse_param,
	.get_tree = cache_get_tree,
	.reconfigure = cache_reconfigure,
};

static int cache_init_context(struct fs_context *fc)
{
	fc->s_fs_info = kzalloc(sizeof(struct cache), GFP_KERNEL);
	if (!fc->s_fs_info)
		return -ENOMEM;
	fc->ops = &cache_context_ops;
	return 0;
}

static void cache_kill(struct super_block *sb)
{
	struct cache *c = sb->s_fs_info;

	if (c && c->oom_registered)
		unregister_oom_notifier(&c->oom_nb);
	if (c && c->shrinker)
		shrinker_free(c->shrinker);
	kill_litter_super(sb);
	if (c)
		list_lru_destroy(&c->pressure);
	kfree(c);
}

static struct file_system_type evictfs = {
	.owner = THIS_MODULE,
	.name = "evictfs",
	.init_fs_context = cache_init_context,
	.parameters = cache_parameters,
	.kill_sb = cache_kill,
};

static int __init cache_init(void)
{
	int ret;

	object_cache = kmem_cache_create("evictfs_object", sizeof(struct object), 0,
					 SLAB_ACCOUNT | SLAB_RECLAIM_ACCOUNT, NULL);
	if (!object_cache)
		return -ENOMEM;
	cache_aops = ram_aops;
	cache_aops.write_begin = cache_write_begin;
	ret = register_filesystem(&evictfs);
	if (ret)
		kmem_cache_destroy(object_cache);
	return ret;
}

static void __exit cache_exit(void)
{
	unregister_filesystem(&evictfs);
	kmem_cache_destroy(object_cache);
}

module_init(cache_init);
module_exit(cache_exit);
MODULE_DESCRIPTION("Experimental whole-file RAM cache");
MODULE_LICENSE("GPL");
