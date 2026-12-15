PORT ?= 8137
HOST ?= buckets.localhost
FILE ?= ../../My Budget.buckets

.DEFAULT_GOAL := web
.PHONY: web categorize clean

# Serve the web app (pie charts at /, swipe categorizer at /categorize.html).
# FILE (default "My Budget.buckets") is exposed to the pie app as
# web/default.buckets so it auto-loads without a manual upload. The categorizer
# writes ONLY to "<FILE> (categorized).buckets"; pass ARGS=--fresh to re-copy it.
#   make                       # serves "My Budget.buckets"
#   make FILE="path/to/x.buckets"
web:
	@if [ -f "$(FILE)" ]; then \
		ln -sf "$$(cd "$$(dirname "$(FILE)")" && pwd)/$$(basename "$(FILE)")" web/default.buckets; \
		echo "Auto-loading: $(FILE)"; \
	else \
		rm -f web/default.buckets; \
		echo "No file '$(FILE)' — upload one in the browser."; \
	fi
	@echo "Serving web at http://$(HOST):$(PORT)/  ·  categorize: http://$(HOST):$(PORT)/categorize.html"
	@./serve.py "$(FILE)" --port $(PORT) --bind :: $(ARGS)

categorize: web

clean:
	@rm -f budget_*.png budget_pies.png web/default.buckets
	@rm -rf __pycache__
	@echo "cleaned"
