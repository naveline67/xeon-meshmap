CFLAGS ?= -O2 -Wall -Wextra

meshprobe: meshprobe.c
	$(CC) $(CFLAGS) -pthread -o $@ $<

clean:
	rm -f meshprobe

.PHONY: clean
