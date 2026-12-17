ifneq ($(KERNELRELEASE),)
obj-m := evictfs.o
else
.PHONY: setup build test pressure stress saturation soak edges neighbors benchmark apps diagnostic kcsan x86 dcache-control stop
setup build test pressure stress saturation soak edges neighbors benchmark apps diagnostic kcsan x86 dcache-control:
	./scripts/vm $@
stop:
	limactl stop evictfs
endif
