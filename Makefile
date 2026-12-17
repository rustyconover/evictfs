ifneq ($(KERNELRELEASE),)
obj-m := evictfs.o
else
.PHONY: setup build test pressure stress saturation benchmark apps diagnostic kcsan x86 stop
setup build test pressure stress saturation benchmark apps diagnostic kcsan x86:
	./scripts/vm $@
stop:
	limactl stop evictfs
endif
