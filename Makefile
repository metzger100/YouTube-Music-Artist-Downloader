IMAGE ?= ytmad:local

.PHONY: ci test build

ci: test build
	docker compose config --quiet
	docker run --rm --read-only $(IMAGE) --help
	docker run --rm --entrypoint livealbumtagger $(IMAGE) --help
	docker run --rm --entrypoint yt-dlp $(IMAGE) --version
	docker run --rm --entrypoint ffmpeg $(IMAGE) -version
	docker run --rm --entrypoint deno $(IMAGE) --version

test:
	docker build --target test .

build:
	docker build --target runtime -t $(IMAGE) .
