FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN install -d -m 0700 -o 65534 -g 65534 /var/lib/strategy-desk
COPY app.py zerodha_accounts.py strategies.py strategy_book.py account_monitor.py runner.py runner_session.py paper.py pgstore.py account_access.py ./
COPY strategy_data/ strategy_data/
COPY templates/ templates/
COPY static/ static/
USER 65534:65534
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "app:create_app()"]
