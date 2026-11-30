FROM php:8.4-cli-alpine
RUN apk add --no-cache postgresql-dev libpq && docker-php-ext-install pdo_pgsql && apk del postgresql-dev
WORKDIR /app
COPY api api
COPY database database
COPY deploy deploy
EXPOSE 8080
CMD ["php", "-S", "0.0.0.0:8080", "deploy/router.php"]
