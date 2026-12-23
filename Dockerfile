FROM python:3.13-slim
COPY vedirect_exporter.py /app/
USER nobody
EXPOSE 9437
ENTRYPOINT ["python3", "-u", "/app/vedirect_exporter.py"]
CMD ["/etc/vedirect-exporter.json"]
