FROM python:3.11-slim

# Prevent Python from writing .pyc files to disk and buffer output
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Install Google Drive client dependencies
# Copy requirements file and install packages. The pillow-heif wheel works on
# many Linux architectures when using slim. If you encounter issues building
# pillow‑heif from source, consider using an image with build tools (e.g.
# python:3.11) and then slimming it down.
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source
COPY src/ ./src/

# Set the default entrypoint to the conversion script. Override by passing a
# different command at runtime.
ENTRYPOINT ["python", "src/drive_heic_to_jpg.py"]