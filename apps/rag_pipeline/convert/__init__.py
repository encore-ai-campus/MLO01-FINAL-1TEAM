"""업로드한 Word · 한글(HWPX) · PDF 를 Markdown 으로 바꿈. 부르는 이름은 `process.convert` 하나.

파일을 여는 일은 별도 프로세스(`child.py`)에서만 합니다. 설정 · DB · 저장소를 모르고, 쪽수 · 시간 · 크기 상한은 인자로 받습니다.
실패는 `ConvertError.code`(`DATA:CONVERT_*`), 경고는 코드 · 개수 · 쪽 번호만. 본문과 파일 이름은 예외 · 경고 · 로그에 넣지 않습니다.
"""
