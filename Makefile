IMAGE    := registry.motu.art/motu/ai-model-hub
DATE_TAG := $(shell date +%Y%m%d)
# NAS 为 x86_64，镜像必须构建为 amd64（Apple Silicon 上会经 QEMU/Rosetta 模拟构建，较慢）
PLATFORM := linux/amd64
# 本机无法直连 docker.io 时经 DaoCloud 镜像源解析基础镜像（内容相同）；网络可直连时置空即可
BASE_CONTEXT := --build-context python:3.11-slim=docker-image://docker.m.daocloud.io/library/python:3.11-slim

.PHONY: build push up down logs dev

## build: 构建镜像并打日期版本 + latest 两个标签（amd64）
build:
	docker build --platform $(PLATFORM) $(BASE_CONTEXT) --provenance=false \
		-t $(IMAGE):$(DATE_TAG) -t $(IMAGE):latest .

## push: 构建后推送日期版本与 latest（保持 latest 指向最新构建）
push: build
	docker push $(IMAGE):$(DATE_TAG)
	docker push $(IMAGE):latest

## save: 导出镜像为 gzip 压缩文件（拷到 NAS 后 docker load -i 加载）
save:
	mkdir -p dist
	docker save $(IMAGE):$(DATE_TAG) $(IMAGE):latest | gzip > dist/ai-model-hub_$(DATE_TAG)_amd64.tar.gz

## up: docker compose 构建并后台启动
up:
	docker compose up -d --build

## down: 停止并移除容器
down:
	docker compose down

## logs: 跟随服务日志
logs:
	docker compose logs -f

## dev: 本机直接运行（需 direnv/mise 已加载依赖）
dev:
	python app.py
