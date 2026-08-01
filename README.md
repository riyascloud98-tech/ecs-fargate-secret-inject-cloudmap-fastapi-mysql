# FastAPI + MySQL on ECS Fargate with Secrets Injection + CI/CD

A reference deployment showing the same application code running two ways:
locally via Docker Compose reading a `.env` file, and on AWS ECS Fargate
reading the identical environment variable names injected directly by ECS
from **Secrets Manager** and **SSM Parameter Store** — no code branching
required beyond "does a `.env` file exist."

## Architecture

```
Local Dev:
  docker compose up  ->  fastapi container (.env)  +  mysql container (.env)

AWS (region: ap-south-1, account: 590183900382):
  CodeCommit repo "demo-app" (push to main)
    -> EventBridge rule -> CodePipeline "demo-app-pipeline"
         Source (CodeCommit)
         -> Build (CodeBuild x2, parallel: demo-fastapi-build, demo-mysql-build)
              builds + pushes image to ECR, emits imagedefinitions.json
         -> Deploy (ECS Deploy action x2)
              updates fastapi-service / mysql-service with the new image

  ECS Fargate Cluster "demo-cluster" (default VPC, public subnets, no NAT)
    mysql-service   (task: mysql container, Cloud Map DNS "mysql.demo.local")
        env  <- SSM Parameter Store: MYSQL_DATABASE, MYSQL_USER
        secret <- Secrets Manager "demo/db-credentials": MYSQL_ROOT_PASSWORD, DB_PASSWORD
    fastapi-service (task: fastapi container, public IP, port 8000)
        env  <- SSM Parameter Store: DB_HOST, DB_PORT, APP_NAME
        secret <- Secrets Manager "demo/db-credentials": DB_USER, DB_PASSWORD, DB_NAME

  Cloud Map private DNS namespace "demo.local" lets fastapi reach mysql at
  mysql.demo.local:3306 without a load balancer.
```

Both Fargate services run at the smallest task size (0.25 vCPU / 0.5 GB) in
public subnets with `assignPublicIp=ENABLED` — no NAT Gateway, no ALB — to
keep this a minimum-cost demo. MySQL uses Fargate ephemeral storage, so data
does not survive a task restart; that's an accepted tradeoff for a test setup.

## How config resolution works

`fastapi-app/app/config.py` loads `.env` via `python-dotenv` **only if a
`.env` file is present** next to the app. The Docker image never ships a
`.env` file (`.dockerignore` excludes it), so in ECS that block is a no-op
and the process reads whatever ECS injected into `os.environ` via the task
definition's `secrets` block. Locally, `docker-compose.yml` passes
`fastapi-app/.env` / `mysql-app/.env` as `env_file`, and the very same
variable names (`DB_HOST`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`, etc.) are set
there. `GET /config-check` on the running app reports which source it used.

## Repository layout

```
fastapi-app/       FastAPI app (main.py, db.py, config.py, models.py)
mysql-app/          mysql:8.0 image + init.sql seed data
docker-compose.yml  local dev stack
infra/               IAM policies, ECS task definitions
buildspec-*.yml     CodeBuild specs (build, push to ECR, emit imagedefinitions.json)
pipeline/           CodePipeline definition (source -> build -> deploy)
```

## Run locally

```
cd fastapi-app && cp .env.example .env   # already present with demo values
cd ../mysql-app && cp .env.example .env  # already present with demo values
docker compose up --build
curl http://localhost:8000/health
curl http://localhost:8000/config-check   # source: ".env file (local)"
curl http://localhost:8000/items
```

## What's deployed in AWS

| Resource | Name |
|---|---|
| ECR repos | `fastapi-app`, `mysql-app` |
| Secrets Manager secret | `demo/db-credentials` (DB_USER, DB_PASSWORD, DB_NAME, MYSQL_ROOT_PASSWORD) |
| SSM parameters | `/demo/DB_HOST`, `/demo/DB_PORT`, `/demo/APP_NAME`, `/demo/MYSQL_DATABASE`, `/demo/MYSQL_USER` |
| ECS cluster | `demo-cluster` (Fargate) |
| ECS services | `fastapi-service`, `mysql-service` |
| Cloud Map namespace | `demo.local` |
| CodeCommit repo | `demo-app` |
| CodeBuild projects | `demo-fastapi-build`, `demo-mysql-build` |
| CodePipeline | `demo-app-pipeline` |
| EventBridge rule | `demo-app-codecommit-trigger` (push to `main` starts the pipeline) |

Get the live FastAPI public IP and hit it:

```
TASK_ARN=$(aws ecs list-tasks --cluster demo-cluster --service-name fastapi-service --query 'taskArns[0]' --output text)
ENI_ID=$(aws ecs describe-tasks --cluster demo-cluster --tasks $TASK_ARN \
  --query 'tasks[0].attachments[0].details[?name==`networkInterfaceId`].value' --output text)
PUBLIC_IP=$(aws ec2 describe-network-interfaces --network-interface-ids $ENI_ID \
  --query 'NetworkInterfaces[0].Association.PublicIp' --output text)
curl http://$PUBLIC_IP:8000/config-check   # source: "ECS injected env vars"
```

Note: the public IP changes on every task replacement (deploy, restart). For
a stable endpoint, add an Application Load Balancer in front of
`fastapi-service` — not included here to keep costs minimal.

## CI/CD

Push to the CodeCommit `main` branch and the pipeline runs automatically:

```
git push origin main
```

Watch it:
```
aws codepipeline get-pipeline-state --name demo-app-pipeline
```

## Teardown

Nothing is deleted automatically. To tear down (in this order, to respect
dependencies):

```
aws ecs update-service --cluster demo-cluster --service fastapi-service --desired-count 0
aws ecs update-service --cluster demo-cluster --service mysql-service --desired-count 0
aws ecs delete-service --cluster demo-cluster --service fastapi-service --force
aws ecs delete-service --cluster demo-cluster --service mysql-service --force
aws ecs delete-cluster --cluster demo-cluster

aws codepipeline delete-pipeline --name demo-app-pipeline
aws codebuild delete-project --name demo-fastapi-build
aws codebuild delete-project --name demo-mysql-build
aws events remove-targets --rule demo-app-codecommit-trigger --ids 1
aws events delete-rule --name demo-app-codecommit-trigger
aws codecommit delete-repository --repository-name demo-app

aws ecr delete-repository --repository-name fastapi-app --force
aws ecr delete-repository --repository-name mysql-app --force

aws secretsmanager delete-secret --secret-id demo/db-credentials --force-delete-without-recovery
aws ssm delete-parameters --names /demo/DB_HOST /demo/DB_PORT /demo/APP_NAME /demo/MYSQL_DATABASE /demo/MYSQL_USER

aws servicediscovery delete-service --id srv-bxzcwmydosjsgacv
aws servicediscovery delete-namespace --id ns-yrxjpazqorgjhwxe

aws s3 rm s3://demo-app-pipeline-artifacts-590183900382 --recursive
aws s3api delete-bucket --bucket demo-app-pipeline-artifacts-590183900382

aws iam delete-role-policy --role-name demo-ecs-task-execution-role --policy-name demo-secrets-access
aws iam detach-role-policy --role-name demo-ecs-task-execution-role --policy-arn arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy
aws iam delete-role --role-name demo-ecs-task-execution-role
aws iam delete-role-policy --role-name demo-codebuild-role --policy-name demo-codebuild-policy
aws iam delete-role --role-name demo-codebuild-role
aws iam delete-role-policy --role-name demo-codepipeline-role --policy-name demo-codepipeline-policy
aws iam delete-role --role-name demo-codepipeline-role
aws iam delete-role-policy --role-name demo-eventbridge-pipeline-role --policy-name demo-start-pipeline
aws iam delete-role --role-name demo-eventbridge-pipeline-role

aws logs delete-log-group --log-group-name /ecs/demo-fastapi
aws logs delete-log-group --log-group-name /ecs/demo-mysql

aws ec2 delete-security-group --group-id sg-0eb16c097b9a66b5b
aws ec2 delete-security-group --group-id sg-018d6469df584628f
```
