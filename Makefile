ifneq ($(KERNELRELEASE),)
obj-m := evictfs.o
else
.PHONY: setup build test pressure stress saturation benchmark apps diagnostic kcsan stop
setup build test pressure stress saturation benchmark apps diagnostic kcsan:
	./scripts/vm $@
stop:
	limactl stop evictfs
endif
