# Use Python 3.11 slim image
FROM python:3.11-slim

# Set working directory
WORKDIR /app

# Copy requirements first (for better caching)
COPY requirements.txt .

# Install dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy all bot files
COPY *.py .

# Create data directory for JSON files
RUN mkdir -p data logs

# Run the main bot
CMD ["python", "-u", "main.py"]
