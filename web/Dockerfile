# nginx:stable-alpine follows the current stable nginx on a supported Alpine release
FROM nginx:stable-alpine
# pull in OS security patches released after the base image was built
RUN apk upgrade --no-cache
COPY default.conf /etc/nginx/conf.d/default.conf
COPY index.html /usr/share/nginx/html/index.html
