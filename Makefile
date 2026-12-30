IMAGE ?= ytmad:local

.PHONY: ci test build

ci: test build
	docker compose config --quiet
	docker run --rm --read-only $(IMAGE) --help
	for command in "library plan" "library sync" "library serve" \
		"albums scan" "albums tag" "albums fix-covers" "download artists" "download releases"; do \
		docker run --rm --read-only $(IMAGE) "$${command% *}" "$${command#* }" --help || exit 1; \
	done
	docker run --rm --entrypoint yt-dlp $(IMAGE) --version
	docker run --rm --entrypoint ffmpeg $(IMAGE) -version
	docker run --rm --entrypoint deno $(IMAGE) --version

test:
	docker build --target test .

build:
	docker build --target runtime -t $(IMAGE) .
