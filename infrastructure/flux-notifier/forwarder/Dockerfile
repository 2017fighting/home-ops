# Multi-stage: build with Go, ship a distroless static runtime (nonroot user,
# no shell — matches restricted PodSecurity).
FROM golang:1.26-alpine AS build
WORKDIR /src
COPY go.mod ./
COPY . .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /bark-forwarder .

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /bark-forwarder /bark-forwarder
USER nonroot:nonroot
ENTRYPOINT ["/bark-forwarder"]
