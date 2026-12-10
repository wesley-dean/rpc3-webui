IMAGE    ?= rpc3-webui
TAG      ?= latest
PORT     ?= 8080
ENV_FILE ?= .env

.DEFAULT_GOAL := build
.PHONY: build run

build:
	docker build \
	  --tag $(IMAGE):$(TAG) \
	  .

run: build
	docker run --rm \
	  --env-file $(ENV_FILE) \
	  --read-only \
	  --tmpfs /tmp \
	  --cap-drop ALL \
	  --security-opt no-new-privileges:true \
	  --publish 127.0.0.1:$(PORT):8080 \
	  $(IMAGE):$(TAG)
