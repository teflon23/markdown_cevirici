# Dönüştürücü imajı: PDF/DOCX -> Markdown. Ağ, model ve web sunucusu içermez.
# Her belge için ayrı, kısa ömürlü bir container çalışır.

FROM python:3.11.18-slim-trixie AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1
WORKDIR /app
# Bağımlılıklar koddan önce: kod değişince bu katman yeniden kurulmaz.
COPY requirements-docker.txt ./
RUN python -m pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore \
      --require-hashes --only-binary=:all: --timeout 300 --retries 10 \
      -r requirements-docker.txt
# Eksik sistem kütüphanesi burada patlasın; yoksa sayfa görselleri sessizce üretilmez.
RUN python -c "import pdfplumber, pypdf, pypdfium2, PIL._imaging"
# Yalnızca adı yazılan dosyalar girer; output/ ve belgeler imaja sızamaz.
COPY legal_structure.py pdf_to_markdown.py docx_to_markdown.py ./

# İsteğe bağlı: docker build --target test .
FROM runtime AS test
COPY build_review.py test_pipeline.py test_docx_pipeline.py ./
RUN python -m unittest

FROM runtime AS final
# root değil; /app salt okunur kalır, yazılan tek yer bağlanan /out klasörüdür.
USER 10001:10001
ENTRYPOINT ["python"]
CMD ["pdf_to_markdown.py", "--help"]