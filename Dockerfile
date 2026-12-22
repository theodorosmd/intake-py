# Image de la passerelle (Python 3.14). L'utilisateur n'est pas root.
# Image de base épinglée par digest (relevé le 22 déc. 2026) : une reconstruction donne la même base.
FROM python:3.14-slim@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin intake
COPY *.py schema.sql ./
COPY evals evals
COPY connaissances connaissances
COPY dossiers dossiers
USER 10001
EXPOSE 8000
# /health vérifie aussi la base : un conteneur sans base est signalé, pas seulement un processus mort.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"
CMD ["fastapi", "run", "main.py", "--port", "8000"]
