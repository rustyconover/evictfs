/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef EVICTFS_COMPAT_H
#define EVICTFS_COMPAT_H

#include <linux/version.h>

/* Only the older list_lru walker passes its lock to the callback. */
#if LINUX_VERSION_CODE < KERNEL_VERSION(6, 13, 0)
#define CACHE_LRU_LOCK_ARG spinlock_t *lock,
#else
#define CACHE_LRU_LOCK_ARG
#endif

/* mkdir now returns a replacement dentry, NULL on success or ERR_PTR. */
#if LINUX_VERSION_CODE < KERNEL_VERSION(6, 15, 0)
typedef int cache_mkdir_result;
#define cache_mkdir_return(error) (error)
#else
typedef struct dentry *cache_mkdir_result;
#define cache_mkdir_return(error) ERR_PTR(error)
#endif

#if LINUX_VERSION_CODE < KERNEL_VERSION(6, 17, 0)
typedef struct file cache_write_context;

static inline void cache_set_dentry_ops(struct super_block *sb)
{
	sb->s_d_op = &simple_dentry_operations;
}
#else
typedef const struct kiocb cache_write_context;

static inline void cache_set_dentry_ops(struct super_block *sb)
{
	static const struct dentry_operations ops = {
		.d_delete = always_delete_dentry,
	};

	set_default_d_op(sb, &ops);
}
#endif

#if LINUX_VERSION_CODE < KERNEL_VERSION(6, 18, 0)
#define cache_drop_inode generic_delete_inode
#else
#define cache_drop_inode inode_just_drop
#endif

#endif
