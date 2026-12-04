FROM python:3.12-slim

# pdfinfo and pdftoppm (poppler) render PDF pages; they run as separate programs
RUN apt-get update \
 && apt-get install -y --no-install-recommends poppler-utils \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# Download homr's models at build time so nothing is fetched while serving
# (rapidocr's title-detection models ship inside its package).
# Then drop what is never used, so each new worker pulls and unpacks less before it starts: music21's corpus of
# scores, OpenCV's face-detection data, and matplotlib with the packages only it needs (music21 lists it but
# imports it only to plot; without it, music21 logs a warning at import). music21's scale files stay: it imports
# that folder when it loads.
RUN pip install --no-cache-dir -r requirements.txt \
 && homr --init \
 && SITE=$(python -c "import sysconfig; print(sysconfig.get_paths()['purelib'])") \
 && find "$SITE/music21/corpus" -mindepth 1 -maxdepth 1 -type d ! -name __pycache__ -exec rm -rf {} + \
 && rm -rf "$SITE/cv2/data" \
 && pip uninstall -y -q matplotlib fonttools contourpy cycler kiwisolver pyparsing python-dateutil

# homr_decoder_fix runs an edited copy of homr's decoder after the first step; it is made here from homr's own file,
# with the onnx package in a throwaway environment so onnx is not in the image.
COPY tools/build_decoder_step.py /tmp/build_decoder_step.py
RUN python -m venv /tmp/onnx-build \
 && /tmp/onnx-build/bin/pip install --no-cache-dir -q onnx==1.23.2 \
 && DECODER=$(python -c "from homr.transformer.configs import default_config as c; print(c.filepaths.decoder_path)") \
 && /tmp/onnx-build/bin/python /tmp/build_decoder_step.py "$DECODER" "${DECODER%.onnx}-xattn-step.onnx" \
 && rm -rf /tmp/onnx-build /tmp/build_decoder_step.py

RUN useradd --create-home omr
USER omr
COPY omr_service ./omr_service

ENV WORK_DIR=/tmp
EXPOSE 8000
# the API; the worker runs the same image with: python -m omr_service.worker
CMD ["uvicorn", "omr_service.app:app", "--host", "0.0.0.0", "--port", "8000"]
