FROM golang:1.27-alpine AS build

WORKDIR /src

COPY go.mod go.sum ./
RUN go mod download

COPY . .
RUN CGO_ENABLED=0 go build -o /eventer .

FROM scratch

COPY --from=build /eventer /eventer

EXPOSE 8282

CMD ["/eventer"]
