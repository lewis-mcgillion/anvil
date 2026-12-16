FROM node:22-alpine AS build
WORKDIR /app
COPY api /app/api
COPY web/package.json web/package-lock.json /app/web/
RUN cd /app/web && npm ci
COPY web /app/web
RUN cd /app/web && npm run build

FROM nginx:1.27-alpine
# The compose service drops every capability, so nginx runs unprivileged: a
# root master would chown its temp directories and exit. Port 8080 needs no
# privilege, and the pid file goes to /tmp, a tmpfs in compose.
RUN sed -i -e '/^user /d' -e 's#^pid .*#pid /tmp/nginx.pid;#' /etc/nginx/nginx.conf \
    && chown -R nginx:nginx /var/cache/nginx
COPY deploy/containers/web.nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/web/dist /usr/share/nginx/html
USER nginx
EXPOSE 8080
