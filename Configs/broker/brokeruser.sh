#!/usr/bin/env bash
set -euo pipefail

USERNAME="broker"

# 检查是否以 root 运行
if [[ "$EUID" -ne 0 ]]; then
    echo "错误：请使用 root 权限运行此脚本"
    exit 1
fi

# 检查账户是否已经存在
if id "$USERNAME" &>/dev/null; then
    echo "账户 $USERNAME 已存在，跳过创建"
else
    # 创建无登录权限的系统账户
    useradd \
        --system \
        --no-create-home \
        --shell /usr/sbin/nologin \
        "$USERNAME"

    echo "已创建系统账户：$USERNAME"
fi

# 确认账户配置
echo
echo "账户信息："
id "$USERNAME"

echo
echo "Shell 配置："
getent passwd "$USERNAME" | cut -d: -f7

echo
echo "完成。"
