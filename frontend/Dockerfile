# Web app for the local Docker Compose setup (backend/compose.yaml). Render builds the web separately.
FROM node:24-alpine AS build
WORKDIR /web
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
# Empty API base: the browser calls /api on this same origin and nginx forwards it to the API.
ARG VITE_CAPTURE_POLL_MS=
ENV VITE_API_BASE_URL= VITE_CAPTURE_POLL_MS=${VITE_CAPTURE_POLL_MS}
RUN npm run build

FROM nginx:1.27-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /web/dist /usr/share/nginx/html
