ifneq ($(KERNELRELEASE),)
obj-m := evictfs.o
else
.PHONY: setup build test pressure stress benchmark apps diagnostic stop
setup build test pressure stress benchmark apps diagnostic:
	./scripts/vm $@
stop:
	limactl stop evictfs
endif
