# 스트리밍 이미지(Flink 의 관리 · 일꾼이 같이 씀). 저장소 맨 위에서: docker build -f apps/rag_stream/Dockerfile -t <이름> .
FROM flink:2.2.2-java17 AS build
USER root
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv python3-dev gcc g++
RUN python3 -m venv /opt/py
COPY apps/rag_stream/requirements.txt /tmp/
RUN /opt/py/bin/pip install --no-cache-dir -r /tmp/requirements.txt \
    && /opt/py/bin/pip install --no-cache-dir --no-deps --no-binary apache-flink "apache-flink==2.2.2"

FROM flink:2.2.2-java17
USER root
RUN apt-get update && apt-get install -y --no-install-recommends python3 libpython3.12t64 && rm -rf /var/lib/apt/lists/*
COPY --from=build /opt/py /opt/py
ADD --chmod=644 --checksum=sha256:f3db8802b23523d6dbc2142ac6c6a5fecdc99881b24d5e1db82256aa32568b6e https://repo1.maven.org/maven2/org/apache/flink/flink-sql-connector-kafka/5.1.0-2.2/flink-sql-connector-kafka-5.1.0-2.2.jar /opt/flink/lib/
ADD --chmod=644 --checksum=sha256:0e2ebee82b3993284ea155668a78a099f17fb95200d852da64dc63d0270acb65 https://repo1.maven.org/maven2/org/apache/flink/flink-sql-parquet/2.2.2/flink-sql-parquet-2.2.2.jar /opt/flink/lib/
# Parquet 형식이 Hadoop 의 설정 클래스를 부름
ADD --chmod=644 --checksum=sha256:6443332781f26a7199009d9517cd1eb013fbf54ca1c9759a2a9e487542b1d52a https://repo1.maven.org/maven2/org/apache/hadoop/hadoop-client-api/3.4.3/hadoop-client-api-3.4.3.jar /opt/flink/lib/
ADD --chmod=644 --checksum=sha256:bd20267b0555766ae84697dd888f074ca326d8e2ec3c0008928a6ac2966c67de https://repo1.maven.org/maven2/org/apache/hadoop/hadoop-client-runtime/3.4.3/hadoop-client-runtime-3.4.3.jar /opt/flink/lib/
RUN cp /opt/flink/opt/flink-python-2.2.2.jar /opt/flink/lib/ \
    && mkdir -p /opt/flink/plugins/s3-fs-hadoop /checkpoints \
    && cp /opt/flink/opt/flink-s3-fs-hadoop-2.2.2.jar /opt/flink/plugins/s3-fs-hadoop/ \
    && chown flink:flink /checkpoints
COPY apps/rag_stream /opt/rag/rag_stream
ENV PATH=/opt/py/bin:$PATH PYTHONPATH=/opt/rag PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PYFLINK_CLIENT_EXECUTABLE=/opt/py/bin/python PYFLINK_EXECUTABLE=/opt/py/bin/python
USER flink
RUN python -c "import rag_stream.anomalies, rag_stream.lineage"
