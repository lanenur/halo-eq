CC ?= cc
PYTHON ?= /usr/bin/python
CFLAGS ?= -O2 -Wall -Wextra
BUNDLE := build/lv2/tanchjim-preview.lv2

.PHONY: preview test
preview: $(BUNDLE)/manifest.ttl $(BUNDLE)/eq.ttl $(BUNDLE)/eq.so

$(BUNDLE):
	mkdir -p $@

$(BUNDLE)/manifest.ttl: preview/manifest.ttl | $(BUNDLE)
	cp $< $@

$(BUNDLE)/eq.ttl: preview/metadata.py | $(BUNDLE)
	$(PYTHON) $< > $@

$(BUNDLE)/eq.so: preview/eq.c | $(BUNDLE)
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -fPIC -shared $(LDFLAGS) -o $@ $< -lm

test: preview
	$(PYTHON) halo_eq.py --selftest
	$(PYTHON) -m unittest discover -s tests
