FROM node:20-bookworm-slim AS frontend-build
WORKDIR /app
COPY frontend/package*.json ./
RUN npm ci
COPY frontend ./
RUN npm run build

FROM python:3.12-slim
WORKDIR /app
COPY backend/requirements.txt ./backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt
COPY backend ./backend
COPY --from=frontend-build /app/dist ./frontend/dist
RUN cp backend/config/dev.example.yaml backend/config/dev.yaml

ENV PYTHONUNBUFFERED=1
EXPOSE 8600
CMD ["python", "backend/run.py", "--profile", "dev"]
