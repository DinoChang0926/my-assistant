# Standard library only: the less there is in here, the less a tool can use
FROM python:3.11-slim

COPY server.py runner.py /sandbox/
RUN mkdir -m 700 /run/sandbox

CMD ["python", "-I", "-u", "/sandbox/server.py"]
