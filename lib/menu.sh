#!/usr/bin/env bash
# 仅在终端无参数启动时加载。每次操作只针对选中的一台服务器。
menu() {
  local choice name answer index=3
  local profiles=()
  printf '\nCodex Network\n\n  1) 测试代理节点并按需切换\n  2) 添加远程服务器\n'
  while IFS= read -r name; do
    profiles[index]="$name"
    printf '  %d) %s\n' "$index" "$name"
    index=$((index + 1))
  done < <(list_targets)
  printf '  0) 退出\n\n'
  while read -r -p '请选择编号：' choice; do
    case "$choice" in
      0|q) return 0 ;;
      1) exec bash "$0" nodes -i ;;
      2)
        printf '请先确认本机代理已开启，且能用 SSH 密钥登录服务器。\n'
        read -r -p '给服务器取个名字 [default]：' name || return 0
        name="${name:-default}"
        valid_name "$name" || { error '请使用字母或数字开头的配置名，可包含下划线和连字符，不能使用 all 或 example。'; continue; }
        if [ -e "$CONFIG_DIR/$name.conf" ]; then
          printf '配置 %s 已存在，请选择对应编号或换个名字。\n' "$name"
          continue
        fi
        bash "$0" init "$name" || return $?
        read -r -p '现在启动隧道并设置登录自启？[y/N] ' answer || return 0
        case "$answer" in y|Y|yes|YES) exec bash "$0" start "$name" ;; esac
        return 0 ;;
    esac
    if [[ "$choice" =~ ^[1-9][0-9]{0,5}$ ]] && [ "$choice" -ge 3 ] && [ "$choice" -lt "$index" ]; then
      name="${profiles[choice]}"
      resolve_target "$name" || return 2
      printf '\n%s (%s)\n  1) 诊断网络\n' "$name" "$MAIN_HOST"
      if [ "$MANAGE_TUNNEL" = yes ]; then
        if can_install_tunnel; then printf '  2) 启动隧道并设置登录自启\n'; fi
        printf '  3) 重启隧道并验证\n  4) 停止隧道并取消登录自启\n'
      fi
      printf '  0) 返回主菜单\n'
      while read -r -p '请选择操作：' answer; do
        case "$answer" in
          0) exec bash "$0" ;;
          1) exec bash "$0" doctor "$name" ;;
        esac
        case "$MANAGE_TUNNEL:$answer" in
          yes:2) if can_install_tunnel; then exec bash "$0" start "$name"; fi ;;
          yes:3) exec bash "$0" repair "$name" ;;
          yes:4) exec bash "$0" stop "$name" ;;
        esac
        printf '请输入菜单中的编号。\n'
      done
      return 0
    fi
    printf '请输入菜单中的编号。\n'
  done
}
