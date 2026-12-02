#!/bin/sh
# Baidu-Auto-Save 一键安装脚本
#
#   curl -fsSL https://raw.githubusercontent.com/lijianbin2/baidu-auto-save/main/install.sh | sh
#
# 可选参数：
#   sh install.sh [安装目录]       默认 ./baidu-auto-save
#   PORT=5006 sh install.sh       面板端口
#   环境变量 IMAGE 可覆盖镜像地址
set -eu

DIR="${1:-baidu-auto-save}"
PORT="${PORT:-5006}"
IMAGE="${IMAGE:-ghcr.io/lijianbin2/baidu-auto-save:latest}"

say()  { printf '%s\n' "$*"; }
fail() { printf '✖ %s\n' "$*" >&2; exit 1; }

# ---------- 检查环境 ----------
command -v docker >/dev/null 2>&1 || fail "没找到 docker，请先安装 Docker：https://docs.docker.com/engine/install/"

if docker compose version >/dev/null 2>&1; then
  COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE="docker-compose"
else
  fail "没找到 docker compose 插件，请安装 docker-compose-plugin 后重试"
fi

if ! docker info >/dev/null 2>&1; then
  fail "当前用户没有 Docker 权限。用 root 运行，或执行：sudo usermod -aG docker \$USER 后重新登录"
fi

# ---------- 准备目录与配置 ----------
mkdir -p "$DIR/config"
cd "$DIR"
INSTALL_DIR="$(pwd)"

# 用安装路径生成独立 compose 项目名，避免同机多次安装互相顶掉容器
if [ -z "${COMPOSE_PROJECT_NAME:-}" ]; then
  COMPOSE_PROJECT_NAME="bas$(printf '%s' "$INSTALL_DIR" | cksum | cut -d' ' -f1)"
fi
export COMPOSE_PROJECT_NAME

if [ -f .env ]; then
  say "✔ 检测到已有 .env，沿用原密码（如需重设请编辑 .env 后重启容器）"
else
  if command -v openssl >/dev/null 2>&1; then
    PASS="$(openssl rand -base64 18 | tr -dc 'A-Za-z0-9' | cut -c1-16)"
  else
    PASS="$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 16)"
  fi
  cat > .env <<EOF
WEBUI_USERNAME=admin
WEBUI_PASSWORD=${PASS}
EOF
  chmod 600 .env 2>/dev/null || true
  say "✔ 已生成面板账号：admin / ${PASS}"
fi

cat > docker-compose.yml <<EOF
name: ${COMPOSE_PROJECT_NAME}
services:
  baidu-auto-save:
    image: ${IMAGE}
    ports:
      - "${PORT}:5006"
    env_file:
      - .env
    environment:
      PORT: "5006"
      CRON: "0 8,18,20 * * *"
      TASK_TIMEOUT: "1800"
    volumes:
      - ./config:/app/config
    restart: unless-stopped
EOF

# ---------- 启动 ----------
say "→ 拉取镜像 ${IMAGE}"
$COMPOSE pull -q

say "→ 启动容器"
$COMPOSE up -d

# ---------- 输出访问地址 ----------
IP=""
if command -v hostname >/dev/null 2>&1 && hostname -I >/dev/null 2>&1; then
  IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
elif command -v ipconfig >/dev/null 2>&1; then
  IP="$(ipconfig getifaddr en0 2>/dev/null || true)"
fi
[ -n "$IP" ] || IP="<本机IP>"

say ""
say "=============================================="
say " 部署完成"
say " 面板地址：http://${IP}:${PORT}"
say " 账号密码：见 ${INSTALL_DIR}/.env"
say ""
say " 下一步：打开面板 → 点「登录百度网盘」→ 浏览器授权 → 回页面点「我已完成授权」"
say " 目录：${INSTALL_DIR}"
say "=============================================="
say ""
say "常用命令："
say "  查看日志  cd ${DIR} && ${COMPOSE} logs -f"
say "  停止      cd ${DIR} && ${COMPOSE} down"
say "  升级      cd ${DIR} && ${COMPOSE} pull && ${COMPOSE} up -d"
