# Static binary on scratch: the drill restarts this image many times, and a
# small image keeps image pull out of the recovery time being measured.
FROM golang:1.22-alpine AS build
WORKDIR /src
COPY go.mod ./
COPY main.go ./
ARG APP_VERSION=dev
RUN CGO_ENABLED=0 go build -trimpath -ldflags "-s -w -X main.version=${APP_VERSION}" -o /checkout-api .

FROM scratch
COPY --from=build /checkout-api /checkout-api
EXPOSE 8080
USER 65532:65532
ENTRYPOINT ["/checkout-api"]
