FROM golang:1.26-bookworm AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY *.go ./
COPY assets/ ./assets/
COPY docs/openapi.json ./docs/
COPY config/PROHIBITED.md ./config/
COPY config/prompts/ ./config/prompts/
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -o /gochujang .

FROM scratch
COPY --from=build /gochujang /app/gochujang
WORKDIR /app
USER 10001:10001
EXPOSE 8091
ENTRYPOINT ["/app/gochujang", "api"]
CMD ["--mode", "replica", "--replica-root", "/data", "--host", "0.0.0.0", "--port", "8091"]
