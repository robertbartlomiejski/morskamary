# For more information, please refer to https://aka.ms/vscode-docker-python
FROM python:3.12-slim

# Keeps Python from generating .pyc files in the container
ENV PYTHONDONTWRITEBYTECODE=1

# Turns off buffering for easier container logging
ENV PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml README.md requirements.txt ./
COPY src ./src
COPY main.py main_real_data.py ./
COPY scripts ./scripts

# Install the editable project only after package metadata and source exist.
RUN python -m pip install -r requirements.txt

# Copy the rest of the repository after the installable package is available.
COPY . .

# Creates a non-root user with an explicit UID and adds permission to access the /app folder
# For more info, please refer to https://aka.ms/vscode-docker-python-configure-containers
RUN adduser -u 5678 --disabled-password --gecos "" appuser && chown -R appuser /app
USER appuser

# Serve a bounded container health/service endpoint on the LoadBalancer port.
CMD ["python", "scripts/container_server.py"]
