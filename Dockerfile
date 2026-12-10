# Local read-only MCP server and loader for the scratch Postgres schema. Local use only.
FROM python:3.12-slim

RUN pip install --no-cache-dir "mcp>=1.7.1,<2" "psycopg[binary]>=3.2,<4"

RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY schema.sql pit.sql loader.py graph_loader.py server.py calc.py quant.py ./
USER app

ENV DATA_DIR=/data PYTHONUNBUFFERED=1
CMD ["python", "/app/server.py"]
