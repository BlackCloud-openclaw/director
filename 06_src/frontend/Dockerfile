FROM nginx:alpine
COPY . /usr/share/nginx/html
# 反向代理配置模板：启动时用 sed 注入 %%DIRECTOR_API_TOKEN%%（可选认证头），
# 渲染为 /etc/nginx/conf.d/default.conf 后再启动 nginx。
COPY nginx.conf.template /tmp/default.conf.template
# 覆盖官方入口：跳过 /docker-entrypoint.d 脚本。这些脚本（尤其
# 20-envsubst-on-templates.sh）会在启动时用 /etc/nginx/templates 重新生成
# default.conf，覆盖掉上面 COPY 进来的代理配置，导致 nginx 不监听 80。
# 用 sed 只替换 %%DIRECTOR_API_TOKEN%% 占位符（busybox envsubst 对变量白名单支持不稳，弃用）。
ENTRYPOINT ["/bin/sh", "-c", "sed \"s|%%DIRECTOR_API_TOKEN%%|${DIRECTOR_API_TOKEN}|g\" /tmp/default.conf.template > /etc/nginx/conf.d/default.conf && exec nginx -g 'daemon off;'"]
