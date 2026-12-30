CC ?= cc
PYTHON ?= python3
CFLAGS ?= -O2 -Wall -Wextra
LADSPA_DIR := build/ladspa
PLUGIN := $(LADSPA_DIR)/tanchjim_preview.so

.PHONY: preview test clean
preview: $(PLUGIN)

$(LADSPA_DIR):
	mkdir -p $@

$(PLUGIN): preview/eq.c | $(LADSPA_DIR)
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -fPIC -shared $(LDFLAGS) -o $@ $< -lm

test: preview
	$(PYTHON) halo_eq.py --selftest
	$(PYTHON) -m unittest discover -s tests

clean:
	rm -rf build
