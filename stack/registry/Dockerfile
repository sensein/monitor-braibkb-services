FROM python:3.12-slim
RUN pip install --no-cache-dir boto3==1.35.99
COPY registry.py /registry.py
USER 65534
CMD ["python", "-u", "/registry.py"]
