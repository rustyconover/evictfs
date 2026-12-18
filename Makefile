ifneq ($(KERNELRELEASE),)
obj-m := evictfs.o
else
.PHONY: setup build test pressure stress saturation soak edges neighbors benchmark duplicate profile sidebyside apps compat al2023 diagnostic kcsan x86 dcache-control stop
setup build test pressure stress saturation soak edges neighbors benchmark duplicate profile sidebyside apps compat al2023 diagnostic kcsan x86 dcache-control:
	./scripts/vm $@
stop:
	./scripts/vm stop
endif
