FROM golang:1.23-alpine AS build
WORKDIR /src
COPY go.mod ./
COPY main.go ./
COPY static ./static
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/status-site .

FROM alpine:3.21
RUN apk add --no-cache ca-certificates
COPY --from=build /out/status-site /usr/local/bin/status-site
USER 65534:65534
EXPOSE 8090
ENTRYPOINT ["status-site"]
