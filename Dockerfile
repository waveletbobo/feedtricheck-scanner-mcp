FROM python:3.12-slim

WORKDIR /app

COPY requirements-mcp.txt ./
RUN pip install --no-cache-dir -r requirements-mcp.txt

COPY mcp_server.py api.py billing.py scan.py ./

# stdio MCP server; SCANNER_API_KEY is injected by the MCP client / Smithery config.
# BILLING_DATA_DIR must point at a writable dir for the billing ledger replay.
ENV BILLING_DATA_DIR=/tmp/feedtricheck-data
RUN mkdir -p /tmp/feedtricheck-data

CMD ["python", "mcp_server.py"]
