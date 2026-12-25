FROM node:24-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates && rm -rf /var/lib/apt/lists/*
RUN npm install -g beeper-cli@0.6.9 && beeper --version && beeper install server
COPY config.json targets/server.json /tmp/
RUN mkdir -p /root/.beeper/targets && mv /tmp/config.json /root/.beeper/ && mv /tmp/server.json /root/.beeper/targets/
COPY reader.py /opt/reader.py
CMD ["python3","/opt/reader.py"]
