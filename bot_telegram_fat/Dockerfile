FROM python:3.12-slim
WORKDIR /app
COPY . /app
ENV HOST=0.0.0.0
ENV PORT=8790
VOLUME ["/app/data"]
EXPOSE 8790
CMD ["python","server.py"]
