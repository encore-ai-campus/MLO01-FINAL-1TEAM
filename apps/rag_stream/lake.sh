#!/bin/bash
# 레이크의 자리를 봄. 관리 · 일꾼 · 이력 조회가 시작할 때 읽어 들임(source). 틀리면 멈춤:
# 마운트되지 않은 폴더에 쓰면 이력이 컨테이너 안에만 쌓이다가 사라짐.
wrong_lake() { echo "LINEAGE_LAKE_URL(${LINEAGE_LAKE_URL:-비어 있음}): $1" >&2; exit 1; }

if [[ -n ${LINEAGE_LAKE_BUCKET:-} && $LINEAGE_LAKE_URL != "s3://$LINEAGE_LAKE_BUCKET" ]]; then
    wrong_lake "LINEAGE_LAKE_BUCKET 과 하나만 적습니다"
fi
case ${LINEAGE_LAKE_URL:-} in
    s3://?*)
        [[ $FLINK_PROPERTIES =~ s3\.access-key:\ [^[:space:]] && $FLINK_PROPERTIES =~ s3\.secret-key:\ [^[:space:]] ]] \
            || wrong_lake "LINEAGE_S3_ACCESS_KEY 와 LINEAGE_S3_SECRET_KEY 가 있어야 합니다" ;;
    file:///?*)
        lake=${LINEAGE_LAKE_URL#file://}
        [[ $(head -n 1 "$lake/.rag-store" 2>/dev/null) == lineage ]] \
            || wrong_lake "이 폴더에 첫 줄이 lineage 인 .rag-store 가 없습니다. 마운트와 LINEAGE_LAKE_FOLDER 를 확인합니다"
        [[ -w $lake ]] || wrong_lake "이 계정($(id))이 쓸 수 없습니다. LINEAGE_LAKE_GID 를 폴더의 그룹에 맞춥니다"
        umask 002 ;;  # PIPE 배치가 같은 그룹으로 지움
    *) wrong_lake "s3://<버킷> 이나 file:///<폴더> 여야 합니다" ;;
esac
