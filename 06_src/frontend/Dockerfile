FROM nginx:alpine
COPY . /usr/share/nginx/html
# 反向代理配置：把 /api /assets /clips 转发到 director-backend，前端与后端同源
COPY nginx.conf /etc/nginx/conf.d/default.conf
# 覆盖官方入口：跳过 /docker-entrypoint.d 脚本。这些脚本（尤其
# 20-envsubst-on-templates.sh）会在启动时用 /etc/nginx/templates 重新生成
# default.conf，覆盖掉上面 COPY 进来的代理配置，导致 nginx 不监听 80。
# 直接用我们的配置启动 nginx（main nginx.conf 仍会 include conf.d/*.conf）。
ENTRYPOINT ["nginx", "-g", "daemon off;"]
CMD []
