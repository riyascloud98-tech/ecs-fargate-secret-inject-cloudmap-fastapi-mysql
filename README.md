# FastAPI + MySQL on ECS Fargate — Secrets Injection & CI/CD Reference

## What this project is

This is a working example of a pattern, not a product. It answers one
question a lot of teams hit the moment they move a containerized app from a
laptop to AWS: **"how do I keep my app's config code identical in both
places, while secrets live safely in AWS instead of in a `.env` file
someone might commit by accident?"**

It's two small services:

- **`fastapi-app`** — a FastAPI CRUD API (`/items`) backed by a database,
  plus a couple of diagnostic endpoints (`/health`, `/config-check`,
  `/db-check`) that exist specifically so you can *see* where configuration
  came from at runtime instead of guessing.
- **`mysql-app`** — a MySQL 8.0 container with a small seed table.

Both run **locally** with Docker Compose, reading a `.env` file. Both run in
**AWS ECS Fargate**, reading the exact same variable names — but there, the
values are injected by ECS itself from **AWS Secrets Manager** and **AWS
Systems Manager Parameter Store**. The application code never checks "am I
local or am I in the cloud" — it just reads `os.environ`, and something
external decides what's in it.

On top of that, there's a full CI/CD pipeline: push to a Git branch, and
AWS builds both container images and redeploys them automatically.

### Why MySQL runs as its own container here (read this before copying the pattern to production)

Running MySQL as an ECS Fargate task is a **deliberate simplification for
this demo**, not something to copy into a real production system without
thinking it through. It exists here so the whole stack — app tier, data
tier, secrets, networking, CI/CD — can be shown as containers end-to-end
without requiring you to first go provision an RDS instance.

In a real production setup you would almost always replace `mysql-app` with
**Amazon RDS for MySQL** (or Aurora) instead. Reasons:

- Fargate storage for a container is **ephemeral** — if the MySQL task
  restarts (crash, deploy, host maintenance), your data is gone. This demo
  accepts that tradeoff on purpose; a real database cannot.
- RDS gives you automated backups, point-in-time restore, Multi-AZ
  failover, and patching — none of which a bare container gives you for
  free.
- Running your own MySQL means *you* own replication, backup scripting, and
  failover — work a managed database service already solves.

Everything else in this README — the secrets injection pattern, the service
discovery pattern, the CI/CD pipeline — applies unchanged if you swap the
`mysql-app` container for an RDS endpoint. Only `DB_HOST` would change (from
a Cloud Map DNS name to an RDS endpoint), and the mysql-specific ECS
service/task definition would simply not exist.

## Architecture at a glance

```
Your machine                          AWS
─────────────                         ───
docker compose up                     CodeCommit repo (git push)
  fastapi container  ← .env               │
  mysql container    ← .env               ▼
                                       EventBridge rule (on push to main)
                                           │
                                           ▼
                                       CodePipeline
                                         Source  → pulls from CodeCommit
                                         Build   → 2x CodeBuild (parallel),
                                                   one per image, pushes to ECR
                                         Deploy  → 2x ECS deploy action,
                                                   updates each service

                                       ECS Fargate cluster
                                         fastapi-service (public IP, port 8000)
                                           ├─ env      ← SSM Parameter Store
                                           └─ secrets  ← Secrets Manager
                                         mysql-service (private, port 3306)
                                           ├─ env      ← SSM Parameter Store
                                           └─ secrets  ← Secrets Manager
                                         both services share a VPC; fastapi
                                         finds mysql via a private DNS name
                                         (AWS Cloud Map), not a hardcoded IP
```

## How configuration works — the one idea this whole project demonstrates

Open [`fastapi-app/app/config.py`](fastapi-app/app/config.py). Every setting
is read exactly once, the same way, regardless of where the app runs:

```python
DB_HOST: str = os.environ.get("DB_HOST", "localhost")
DB_USER: str = os.environ.get("DB_USER", "demo")
DB_PASSWORD: str = os.environ.get("DB_PASSWORD", "")
```

The app is never told "you're running locally" or "you're running in ECS."
What changes is **who fills `os.environ` before that line runs**:

**Locally**, a small block at the top of `config.py` loads a `.env` file if
one exists next to the app:

```python
_ENV_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
if os.path.exists(_ENV_FILE):
    load_dotenv(_ENV_FILE)
```

`docker-compose.yml` points each container at its own `.env` file
(`fastapi-app/.env`, `mysql-app/.env`). The Docker image itself never
contains a `.env` file — it's excluded via `.dockerignore` — so this only
ever fires when you run the app yourself via `docker compose`.

**In ECS**, there is no `.env` file to find, so that block does nothing.
Instead, the **ECS task definition** tells ECS to fetch specific values from
Secrets Manager and Parameter Store and place them into the container's
environment *before your process starts* — your code never calls AWS
directly, it just finds `os.environ["DB_PASSWORD"]` already sitting there.
This is configured in the `secrets` array of the task definition:

```json
"secrets": [
  {
    "name": "DB_PASSWORD",
    "valueFrom": "arn:aws:secretsmanager:AWS_REGION:AWS_ACCOUNT_ID:secret:demo/db-credentials:DB_PASSWORD::"
  },
  {
    "name": "DB_HOST",
    "valueFrom": "arn:aws:ssm:AWS_REGION:AWS_ACCOUNT_ID:parameter/demo/DB_HOST"
  }
]
```

Same mechanism, two different sources:

- A **Secrets Manager** ARN ending in `:KEY::` pulls one key out of a JSON
  secret. `demo/db-credentials` stores `DB_USER`, `DB_PASSWORD`, `DB_NAME`,
  and `MYSQL_ROOT_PASSWORD` together as one JSON object.
- An **SSM Parameter Store** ARN pulls a single named parameter.

Call `GET /config-check` on a running instance of the app and it tells you,
in plain text, which source it used — so you never have to take this on
faith.

### SSM Parameter Store: `String` vs `SecureString`

This project's Parameter Store values (`DB_HOST`, `DB_PORT`, `APP_NAME`,
etc.) are stored as plain `String` type, because none of them are secret —
they're a hostname, a port number, an app label. Nothing sensitive.

**If you add a parameter that *is* sensitive**, create it as `SecureString`
instead:

```bash
aws ssm put-parameter \
  --name "/demo/SOME_SENSITIVE_VALUE" \
  --value "..." \
  --type SecureString
```

`SecureString` values are encrypted at rest with a KMS key (the AWS-managed
`alias/aws/ssm` key by default). **No application code changes and no
task-definition syntax changes are required** — ECS resolves `SecureString`
and `String` parameters through the exact same `valueFrom` field, decrypts
automatically, and hands your container a plain environment variable either
way. The only extra requirement: if you switch to your *own* KMS key
(instead of the AWS-managed default), the ECS task execution role's IAM
policy also needs `kms:Decrypt` on that key, in addition to
`ssm:GetParameters`.

## Repository layout

```
fastapi-app/          FastAPI service
  app/
    main.py             routes: /health, /config-check, /db-check, /items
    db.py                SQLAlchemy engine + session
    config.py            reads os.environ, loads .env locally only
    models.py             Item table definition
    schemas.py            Pydantic request/response models
  Dockerfile
  requirements.txt
  .env.example          copy to .env for local runs
mysql-app/             MySQL 8.0 image (demo purposes — see note above)
  Dockerfile
  init.sql               creates the items table + two seed rows
  .env.example
docker-compose.yml     local dev: both containers, wired together
infra/                  IAM trust/permission policies, ECS task definitions
buildspec-fastapi.yml  CodeBuild: build + push fastapi image
buildspec-mysql.yml    CodeBuild: build + push mysql image
pipeline/
  codepipeline.json      full CodePipeline definition (source→build→deploy)
```

---

## Part 1 — Run it locally

You need Docker Desktop running. Nothing else.

```bash
cp fastapi-app/.env.example fastapi-app/.env
cp mysql-app/.env.example mysql-app/.env

docker compose up --build
```

Wait for `demo-mysql` to report healthy, then check the app:

```bash
curl http://localhost:8000/health
curl http://localhost:8000/config-check    # should say: ".env file (local)"
curl http://localhost:8000/items
curl -X POST http://localhost:8000/items \
  -H "Content-Type: application/json" \
  -d '{"name":"Test Item","description":"local test","price":9.99}'
```

Tear down when done: `docker compose down`

---

## Part 2 — Build this in AWS, step by step

Everything below uses the AWS CLI so every step is a command you can read,
not a console click you have to guess at later. Set these once and every
command below just works — copy-paste top to bottom:

```bash
export AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export AWS_REGION=ap-south-1          # change to your preferred region
export REGISTRY=$AWS_ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com
```

> Every command from here on assumes those three variables are set in your
> current shell session. If you open a new terminal, re-export them first.

### Step 1 — Create the two ECR repositories

ECR is where your Docker images live in AWS — think of it as your private
Docker Hub.

```bash
aws ecr create-repository --repository-name fastapi-app \
  --region $AWS_REGION --image-scanning-configuration scanOnPush=true

aws ecr create-repository --repository-name mysql-app \
  --region $AWS_REGION --image-scanning-configuration scanOnPush=true
```

### Step 2 — Build and push both images

```bash
aws ecr get-login-password --region $AWS_REGION \
  | docker login --username AWS --password-stdin $REGISTRY

docker build -t $REGISTRY/fastapi-app:latest ./fastapi-app
docker build -t $REGISTRY/mysql-app:latest ./mysql-app

docker push $REGISTRY/fastapi-app:latest
docker push $REGISTRY/mysql-app:latest
```

### Step 3 — Create the secret and parameters the app will read

This is the heart of the whole project: one JSON secret holding the
sensitive values, and a handful of plain parameters holding everything
that isn't sensitive.

```bash
# One secret, holding everything sensitive as JSON keys.
# Change these sample passwords before using this anywhere real.
aws secretsmanager create-secret \
  --name demo/db-credentials \
  --description "Demo DB credentials for FastAPI+MySQL ECS Fargate demo" \
  --secret-string '{"DB_USER":"demo","DB_PASSWORD":"ChangeMe123!","DB_NAME":"demo","MYSQL_ROOT_PASSWORD":"ChangeMeToo456!"}' \
  --region $AWS_REGION

# Plain, non-sensitive config values.
aws ssm put-parameter --name "/demo/DB_HOST" --value "mysql.demo.local" --type String --region $AWS_REGION
aws ssm put-parameter --name "/demo/DB_PORT" --value "3306" --type String --region $AWS_REGION
aws ssm put-parameter --name "/demo/APP_NAME" --value "fastapi-demo-ecs" --type String --region $AWS_REGION
aws ssm put-parameter --name "/demo/MYSQL_DATABASE" --value "demo" --type String --region $AWS_REGION
aws ssm put-parameter --name "/demo/MYSQL_USER" --value "demo" --type String --region $AWS_REGION
```

> **Note for Windows Git Bash users:** Git Bash auto-converts leading-slash
> paths like `/demo/DB_HOST` into a Windows filesystem path before AWS CLI
> ever sees it, which breaks this command with a confusing "must be a fully
> qualified name" error. If you hit that, prefix the command with
> `MSYS_NO_PATHCONV=1`.

**Why a secret for some values and plain parameters for others?** Secrets
Manager costs money per secret per month and is built for things like
passwords — it supports automatic rotation. Parameter Store's `String` tier
is free and built for configuration that isn't sensitive, like hostnames.
Use Secrets Manager for credentials, Parameter Store for everything else —
and reach for SSM `SecureString` (see above) for values that are sensitive
but don't need rotation.

### Step 4 — Create the IAM role ECS needs to fetch those secrets

ECS doesn't automatically have permission to read your secrets. You grant
that permission to a role, and every task that runs uses that role to pull
its own configuration at startup — this is the **task execution role**, not
to be confused with a task role (which your app code would use to call AWS
APIs itself; this project's app doesn't need one).

```bash
cat > /tmp/trust-ecs-tasks.json <<'EOF'
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow", "Principal": { "Service": "ecs-tasks.amazonaws.com" }, "Action": "sts:AssumeRole" }
  ]
}
EOF

aws iam create-role \
  --role-name demo-ecs-task-execution-role \
  --assume-role-policy-document file:///tmp/trust-ecs-tasks.json

# The AWS-managed baseline permissions every ECS task needs (pull images, write logs).
aws iam attach-role-policy \
  --role-name demo-ecs-task-execution-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy

# Our specific permissions: read this one secret, these specific parameters,
# and create the two CloudWatch log groups this app writes to.
cat > /tmp/ecs-secrets-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "SecretsManagerRead",
      "Effect": "Allow",
      "Action": ["secretsmanager:GetSecretValue"],
      "Resource": "arn:aws:secretsmanager:$AWS_REGION:$AWS_ACCOUNT_ID:secret:demo/db-credentials-*"
    },
    {
      "Sid": "SSMParameterRead",
      "Effect": "Allow",
      "Action": ["ssm:GetParameters", "ssm:GetParameter"],
      "Resource": "arn:aws:ssm:$AWS_REGION:$AWS_ACCOUNT_ID:parameter/demo/*"
    },
    {
      "Sid": "CloudWatchLogGroupCreate",
      "Effect": "Allow",
      "Action": ["logs:CreateLogGroup"],
      "Resource": [
        "arn:aws:logs:$AWS_REGION:$AWS_ACCOUNT_ID:log-group:/ecs/demo-mysql:*",
        "arn:aws:logs:$AWS_REGION:$AWS_ACCOUNT_ID:log-group:/ecs/demo-fastapi:*"
      ]
    }
  ]
}
EOF

aws iam put-role-policy \
  --role-name demo-ecs-task-execution-role \
  --policy-name demo-secrets-access \
  --policy-document file:///tmp/ecs-secrets-policy.json
```

**Principle of least privilege in action:** notice the `Resource` fields are
scoped to *this specific secret* and *this specific parameter path*, not
`"*"`. If someone compromises this task, they can't use its permissions to
read unrelated secrets elsewhere in your account.

### Step 5 — Networking: cluster, security groups, and how services find each other

Two containers on two different tasks need a way to find each other without
hardcoded IPs (Fargate tasks get a new random private IP every time they
restart), and a firewall rule that only lets the right traffic through.

```bash
# The cluster itself is just a logical grouping — free to create, free to leave empty.
aws ecs create-cluster --cluster-name demo-cluster --region $AWS_REGION

# Look up your default VPC and its subnets (or supply your own VPC ID here).
VPC_ID=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true \
  --query 'Vpcs[0].VpcId' --output text --region $AWS_REGION)
SUBNET_IDS=$(aws ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC_ID" \
  --query 'Subnets[].SubnetId' --output text --region $AWS_REGION | tr '\t' ',')

# Security group for mysql: only reachable from inside the VPC by fastapi.
MYSQL_SG=$(aws ec2 create-security-group --group-name demo-mysql-sg \
  --description "Allow MySQL from fastapi SG only" --vpc-id $VPC_ID \
  --region $AWS_REGION --query 'GroupId' --output text)

# Security group for fastapi: reachable on port 8000 from anywhere (it's the public API).
FASTAPI_SG=$(aws ec2 create-security-group --group-name demo-fastapi-sg \
  --description "Allow 8000 from internet" --vpc-id $VPC_ID \
  --region $AWS_REGION --query 'GroupId' --output text)

aws ec2 authorize-security-group-ingress --group-id $FASTAPI_SG \
  --protocol tcp --port 8000 --cidr 0.0.0.0/0 --region $AWS_REGION

# The key rule: mysql only accepts 3306 traffic that's coming from something
# wearing the fastapi security group — not from any IP, from that *identity*.
aws ec2 authorize-security-group-ingress --group-id $MYSQL_SG \
  --protocol tcp --port 3306 --source-group $FASTAPI_SG --region $AWS_REGION
```

Now the DNS piece — **AWS Cloud Map**. This is what lets `fastapi-service`
reach `mysql-service` by a stable name (`mysql.demo.local`) instead of an
IP address that changes every time the mysql task restarts:

```bash
# A private DNS namespace, only resolvable from inside this VPC.
NS_OP=$(aws servicediscovery create-private-dns-namespace \
  --name demo.local --vpc $VPC_ID --region $AWS_REGION --query 'OperationId' --output text)

# Wait a few seconds, then fetch the namespace ID this operation created.
sleep 10
NAMESPACE_ID=$(aws servicediscovery get-operation --operation-id $NS_OP \
  --region $AWS_REGION --query 'Operation.Targets.NAMESPACE' --output text)

# Register a Cloud Map "service" named mysql inside that namespace.
# ECS will keep this pointed at whichever IP the current mysql task has.
SD_SERVICE_ID=$(aws servicediscovery create-service \
  --name mysql --namespace-id $NAMESPACE_ID \
  --dns-config "NamespaceId=$NAMESPACE_ID,DnsRecords=[{Type=A,TTL=10}]" \
  --health-check-custom-config FailureThreshold=1 \
  --region $AWS_REGION --query 'Service.Id' --output text)
```

**How the pieces connect at request time:** the fastapi container reads
`DB_HOST` from its environment (value: `mysql.demo.local`, injected from
Parameter Store). It asks the OS to resolve that name. Because the
container is inside the VPC, the VPC's DNS resolver checks Cloud Map,
finds whatever IP is currently registered under `mysql.demo.local`, and
returns it. The security group rule from above is what actually lets the
TCP connection through once it knows the address.

### Step 6 — CloudWatch log groups

Pre-create these so the ECS task execution role doesn't need
`logs:CreateLogGroup` at all — cleaner permissions, one less thing that can
fail at task startup.

```bash
aws logs create-log-group --log-group-name "/ecs/demo-fastapi" --region $AWS_REGION
aws logs create-log-group --log-group-name "/ecs/demo-mysql" --region $AWS_REGION
```

### Step 7 — Register the task definitions

A task definition is the blueprint for a container: which image, how much
CPU/memory, which environment variables and secrets, which log group. The
files under `infra/` and `pipeline/` in this repo are **templates** — they
use the literal placeholder text `AWS_ACCOUNT_ID` and `AWS_REGION` instead
of a real account number, on purpose, so nobody's AWS account ID ends up
sitting in git history. Render each template with your real values
substituted before handing it to the AWS CLI:

```bash
sed -e "s/AWS_ACCOUNT_ID/$AWS_ACCOUNT_ID/g" -e "s/AWS_REGION/$AWS_REGION/g" \
  infra/task-def-fastapi.json > /tmp/task-def-fastapi.json
sed -e "s/AWS_ACCOUNT_ID/$AWS_ACCOUNT_ID/g" -e "s/AWS_REGION/$AWS_REGION/g" \
  infra/task-def-mysql.json > /tmp/task-def-mysql.json

aws ecs register-task-definition --cli-input-json file:///tmp/task-def-mysql.json --region $AWS_REGION
aws ecs register-task-definition --cli-input-json file:///tmp/task-def-fastapi.json --region $AWS_REGION
```

Both are sized at **0.25 vCPU / 0.5 GB memory** — the smallest Fargate task
size available — because this is a demo, not a production workload sized
for real traffic.

### Step 8 — Create the two ECS services

A **service** is what actually keeps a task running, restarts it if it
crashes, and (later) is what the CI/CD pipeline updates on every deploy.
Create mysql first since fastapi expects to find it:

```bash
aws ecs create-service \
  --cluster demo-cluster \
  --service-name mysql-service \
  --task-definition demo-mysql \
  --desired-count 1 \
  --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[$SUBNET_IDS],securityGroups=[$MYSQL_SG],assignPublicIp=ENABLED}" \
  --service-registries "registryArn=arn:aws:servicediscovery:$AWS_REGION:$AWS_ACCOUNT_ID:service/$SD_SERVICE_ID" \
  --region $AWS_REGION

aws ecs create-service \
  --cluster demo-cluster \
  --service-name fastapi-service \
  --task-definition demo-fastapi \
  --desired-count 1 \
  --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[$SUBNET_IDS],securityGroups=[$FASTAPI_SG],assignPublicIp=ENABLED}" \
  --region $AWS_REGION
```

That `--service-registries` flag on `mysql-service` is the entire trick
behind Step 5's DNS setup — it tells ECS "keep the Cloud Map record for
this service pointed at whatever task is currently running."

### Step 9 — Verify it's actually working

```bash
aws ecs describe-services --cluster demo-cluster \
  --services fastapi-service mysql-service --region $AWS_REGION \
  --query 'services[].{name:serviceName,running:runningCount,desired:desiredCount}' --output table
```

Once both show `running == desired`, find the fastapi task's public IP and
hit it:

```bash
TASK_ARN=$(aws ecs list-tasks --cluster demo-cluster --service-name fastapi-service \
  --region $AWS_REGION --query 'taskArns[0]' --output text)
ENI_ID=$(aws ecs describe-tasks --cluster demo-cluster --tasks $TASK_ARN --region $AWS_REGION \
  --query 'tasks[0].attachments[0].details[?name==`networkInterfaceId`].value' --output text)
PUBLIC_IP=$(aws ec2 describe-network-interfaces --network-interface-ids $ENI_ID \
  --region $AWS_REGION --query 'NetworkInterfaces[0].Association.PublicIp' --output text)

curl http://$PUBLIC_IP:8000/health
curl http://$PUBLIC_IP:8000/config-check   # should say: "ECS injected env vars"
curl http://$PUBLIC_IP:8000/items
```

If `/config-check` reports `"ECS injected env vars"` and `/items` returns
the seeded rows, the whole chain — Secrets Manager, Parameter Store, ECS
injection, Cloud Map DNS, security groups — is working end to end.

> The public IP changes every time the task restarts (new deploy, crash
> recovery). For a stable address, put an Application Load Balancer in
> front of `fastapi-service`. This project skips that to keep the demo's
> AWS bill as close to zero as possible — the tradeoff is a manual IP
> lookup after every deploy.

---

## Part 3 — CI/CD: push to Git, AWS builds and deploys automatically

The pipeline has three stages: **Source** (pulls your code), **Build** (two
CodeBuild projects, one per image, running in parallel), **Deploy** (updates
each ECS service with the freshly built image). A push to `main` triggers
all of it with no manual step.

### Step 1 — Create the CodeCommit repository and push your code

```bash
aws codecommit create-repository --repository-name demo-app \
  --repository-description "FastAPI + MySQL ECS Fargate demo" --region $AWS_REGION

git init
git remote add origin https://git-codecommit.$AWS_REGION.amazonaws.com/v1/repos/demo-app

# Use the AWS CLI's built-in credential helper instead of a static key/secret
# in git config — it generates a short-lived token per push.
git config credential.helper '!aws codecommit credential-helper $@'
git config credential.UseHttpPath true

git add -A
git commit -m "Initial commit"
git branch -M main
git push -u origin main
```

> **If `git push` hangs with no output:** on Windows, Git Credential Manager
> (`credential.helper=manager` from the system-wide gitconfig) may intercept
> the request before your local override runs, and silently wait for an
> interactive prompt that never appears headlessly. Fix it by clearing the
> inherited helper first: `git config --unset-all credential.helper`, then
> re-add only the AWS one as shown above.

### Step 2 — S3 bucket for pipeline artifacts

CodePipeline needs somewhere to hand off files between stages (the built
image reference goes from Build to Deploy through here).

```bash
BUCKET="demo-app-pipeline-artifacts-$AWS_ACCOUNT_ID"

aws s3api create-bucket --bucket $BUCKET --region $AWS_REGION \
  --create-bucket-configuration LocationConstraint=$AWS_REGION

aws s3api put-bucket-versioning --bucket $BUCKET \
  --versioning-configuration Status=Enabled --region $AWS_REGION

aws s3api put-public-access-block --bucket $BUCKET --region $AWS_REGION \
  --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
```

### Step 3 — IAM roles for CodeBuild and CodePipeline

Same idea as Step 4 in Part 2: each AWS service that acts on your behalf
gets its own role, scoped to only what it needs.

**CodeBuild's role** needs to: pull source from CodeCommit, push images to
ECR, write build logs, read/write the artifact bucket.

```bash
cat > /tmp/trust-codebuild.json <<'EOF'
{
  "Version": "2012-10-17",
  "Statement": [{ "Effect": "Allow", "Principal": { "Service": "codebuild.amazonaws.com" }, "Action": "sts:AssumeRole" }]
}
EOF

aws iam create-role --role-name demo-codebuild-role \
  --assume-role-policy-document file:///tmp/trust-codebuild.json

cat > /tmp/codebuild-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "Logs", "Effect": "Allow",
      "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
      "Resource": "arn:aws:logs:$AWS_REGION:$AWS_ACCOUNT_ID:log-group:/aws/codebuild/*"
    },
    {
      "Sid": "S3Artifacts", "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:GetBucketLocation", "s3:GetBucketAcl"],
      "Resource": ["arn:aws:s3:::$BUCKET", "arn:aws:s3:::$BUCKET/*"]
    },
    { "Sid": "ECRAuth", "Effect": "Allow", "Action": ["ecr:GetAuthorizationToken"], "Resource": "*" },
    {
      "Sid": "ECRPush", "Effect": "Allow",
      "Action": ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage",
                 "ecr:PutImage", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload"],
      "Resource": ["arn:aws:ecr:$AWS_REGION:$AWS_ACCOUNT_ID:repository/fastapi-app",
                   "arn:aws:ecr:$AWS_REGION:$AWS_ACCOUNT_ID:repository/mysql-app"]
    },
    {
      "Sid": "CodeCommitRead", "Effect": "Allow", "Action": ["codecommit:GitPull"],
      "Resource": "arn:aws:codecommit:$AWS_REGION:$AWS_ACCOUNT_ID:demo-app"
    }
  ]
}
EOF

aws iam put-role-policy --role-name demo-codebuild-role \
  --policy-name demo-codebuild-policy --policy-document file:///tmp/codebuild-policy.json
```

**CodePipeline's role** needs to: read the artifact bucket, read from
CodeCommit, start CodeBuild runs, and update ECS services.

```bash
cat > /tmp/trust-codepipeline.json <<'EOF'
{
  "Version": "2012-10-17",
  "Statement": [{ "Effect": "Allow", "Principal": { "Service": "codepipeline.amazonaws.com" }, "Action": "sts:AssumeRole" }]
}
EOF

aws iam create-role --role-name demo-codepipeline-role \
  --assume-role-policy-document file:///tmp/trust-codepipeline.json

cat > /tmp/codepipeline-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "S3Artifacts", "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:GetBucketLocation", "s3:GetBucketVersioning", "s3:ListBucket"],
      "Resource": ["arn:aws:s3:::$BUCKET", "arn:aws:s3:::$BUCKET/*"]
    },
    {
      "Sid": "CodeCommit", "Effect": "Allow",
      "Action": ["codecommit:GetBranch", "codecommit:GetCommit", "codecommit:UploadArchive",
                 "codecommit:GetUploadArchiveStatus", "codecommit:CancelUploadArchive", "codecommit:GetRepository"],
      "Resource": "arn:aws:codecommit:$AWS_REGION:$AWS_ACCOUNT_ID:demo-app"
    },
    {
      "Sid": "CodeBuild", "Effect": "Allow", "Action": ["codebuild:BatchGetBuilds", "codebuild:StartBuild"],
      "Resource": ["arn:aws:codebuild:$AWS_REGION:$AWS_ACCOUNT_ID:project/demo-fastapi-build",
                   "arn:aws:codebuild:$AWS_REGION:$AWS_ACCOUNT_ID:project/demo-mysql-build"]
    },
    {
      "Sid": "ECSDeploy", "Effect": "Allow",
      "Action": ["ecs:DescribeServices", "ecs:DescribeTaskDefinition", "ecs:DescribeTasks",
                 "ecs:ListTasks", "ecs:RegisterTaskDefinition", "ecs:UpdateService"],
      "Resource": "*"
    },
    {
      "Sid": "PassRole", "Effect": "Allow", "Action": "iam:PassRole",
      "Resource": "arn:aws:iam::$AWS_ACCOUNT_ID:role/demo-ecs-task-execution-role",
      "Condition": { "StringEqualsIfExists": { "iam:PassedToService": "ecs-tasks.amazonaws.com" } }
    }
  ]
}
EOF

aws iam put-role-policy --role-name demo-codepipeline-role \
  --policy-name demo-codepipeline-policy --policy-document file:///tmp/codepipeline-policy.json
```

### Step 4 — Create the two CodeBuild projects

Each one builds one image, using the matching `buildspec-*.yml` file in the
repo root, which builds the image, pushes it to ECR, and writes an
`imagedefinitions.json` file that tells the Deploy stage which image tag to
roll out.

```bash
aws codebuild create-project \
  --name demo-fastapi-build \
  --source type=CODEPIPELINE,buildspec=buildspec-fastapi.yml \
  --artifacts type=CODEPIPELINE \
  --environment "type=LINUX_CONTAINER,image=aws/codebuild/amazonlinux2-x86_64-standard:5.0,computeType=BUILD_GENERAL1_SMALL,privilegedMode=true,environmentVariables=[{name=AWS_REGION,value=$AWS_REGION},{name=ECR_REGISTRY,value=$REGISTRY}]" \
  --service-role arn:aws:iam::$AWS_ACCOUNT_ID:role/demo-codebuild-role \
  --region $AWS_REGION

aws codebuild create-project \
  --name demo-mysql-build \
  --source type=CODEPIPELINE,buildspec=buildspec-mysql.yml \
  --artifacts type=CODEPIPELINE \
  --environment "type=LINUX_CONTAINER,image=aws/codebuild/amazonlinux2-x86_64-standard:5.0,computeType=BUILD_GENERAL1_SMALL,privilegedMode=true,environmentVariables=[{name=AWS_REGION,value=$AWS_REGION},{name=ECR_REGISTRY,value=$REGISTRY}]" \
  --service-role arn:aws:iam::$AWS_ACCOUNT_ID:role/demo-codebuild-role \
  --region $AWS_REGION
```

`privilegedMode=true` is required because building a Docker image inside a
CodeBuild container means running Docker-in-Docker.

### Step 5 — Create the pipeline

`pipeline/codepipeline.json` is a template too — render it the same way as
Step 7 in Part 2, then create it:

```bash
sed "s/AWS_ACCOUNT_ID/$AWS_ACCOUNT_ID/g" pipeline/codepipeline.json > /tmp/codepipeline.json
aws codepipeline create-pipeline --cli-input-json file:///tmp/codepipeline.json --region $AWS_REGION
```

This pipeline is deliberately structured with **two build actions running
in parallel** (same `runOrder`) and **two deploy actions running in
parallel**, one pair per image — so a change to either service builds and
deploys independently without waiting on the other.

### Step 6 — Wire up the trigger (push to `main` → pipeline runs)

The pipeline as created above only runs when something starts it. This
EventBridge rule watches CodeCommit and starts the pipeline automatically
on every push to `main`.

```bash
cat > /tmp/trust-eventbridge.json <<'EOF'
{
  "Version": "2012-10-17",
  "Statement": [{ "Effect": "Allow", "Principal": { "Service": "events.amazonaws.com" }, "Action": "sts:AssumeRole" }]
}
EOF

aws iam create-role --role-name demo-eventbridge-pipeline-role \
  --assume-role-policy-document file:///tmp/trust-eventbridge.json

cat > /tmp/eventbridge-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow", "Action": "codepipeline:StartPipelineExecution",
    "Resource": "arn:aws:codepipeline:$AWS_REGION:$AWS_ACCOUNT_ID:demo-app-pipeline"
  }]
}
EOF

aws iam put-role-policy --role-name demo-eventbridge-pipeline-role \
  --policy-name demo-start-pipeline --policy-document file:///tmp/eventbridge-policy.json

aws events put-rule \
  --name demo-app-codecommit-trigger \
  --event-pattern "{\"source\":[\"aws.codecommit\"],\"detail-type\":[\"CodeCommit Repository State Change\"],\"resources\":[\"arn:aws:codecommit:$AWS_REGION:$AWS_ACCOUNT_ID:demo-app\"],\"detail\":{\"event\":[\"referenceCreated\",\"referenceUpdated\"],\"referenceType\":[\"branch\"],\"referenceName\":[\"main\"]}}" \
  --state ENABLED --region $AWS_REGION

aws events put-targets \
  --rule demo-app-codecommit-trigger \
  --targets "Id=1,Arn=arn:aws:codepipeline:$AWS_REGION:$AWS_ACCOUNT_ID:demo-app-pipeline,RoleArn=arn:aws:iam::$AWS_ACCOUNT_ID:role/demo-eventbridge-pipeline-role" \
  --region $AWS_REGION
```

### Step 7 — Prove it works

```bash
echo "# trigger a deploy" >> README.md
git add README.md
git commit -m "Trigger pipeline"
git push origin main
```

Watch it run:

```bash
aws codepipeline get-pipeline-state --name demo-app-pipeline --region $AWS_REGION \
  --query 'stageStates[].{stage:stageName,status:latestExecution.status}' --output table
```

When `Deploy` shows `Succeeded`, both ECS services are running the image
that was just built from your push — check the task definition revision
number went up:

```bash
aws ecs describe-services --cluster demo-cluster --services fastapi-service mysql-service \
  --region $AWS_REGION --query 'services[].{name:serviceName,taskDef:taskDefinition}' --output table
```

---

## Cost control

Nothing here is free, but nothing is large either at this scale. The
dominant cost is Fargate compute, which is billed **only while tasks are
running**. Everything else is small flat fees or usage-based pennies.

**To stop the biggest cost without losing your setup** — scale the services
to zero, or delete them (task definitions, images, pipeline, and secrets
all stay intact for a fast redeploy later):

```bash
aws ecs update-service --cluster demo-cluster --service fastapi-service --desired-count 0 --region $AWS_REGION
aws ecs update-service --cluster demo-cluster --service mysql-service --desired-count 0 --region $AWS_REGION

# once both show runningCount: 0, delete the service definitions themselves:
aws ecs delete-service --cluster demo-cluster --service fastapi-service --region $AWS_REGION
aws ecs delete-service --cluster demo-cluster --service mysql-service --region $AWS_REGION
```

Redeploying later is just re-running Step 8 of Part 2 — the task
definitions, IAM roles, secrets, and images are all still there.

**What keeps a small cost even with zero services running:** the Secrets
Manager secret (billed per month, whether or not it's read), the
CodePipeline itself (a small flat monthly fee per active pipeline), and
storage for ECR images / S3 artifacts / CloudWatch logs (all usage-based
and small at this scale). The ECS cluster, task definitions, Cloud Map
namespace, Parameter Store values, IAM roles, and security groups cost
nothing to leave in place.

## Full teardown

Delete everything, in dependency order — services first, then the things
that reference them, then the foundational pieces:

```bash
aws ecs update-service --cluster demo-cluster --service fastapi-service --desired-count 0 --region $AWS_REGION
aws ecs update-service --cluster demo-cluster --service mysql-service --desired-count 0 --region $AWS_REGION
aws ecs delete-service --cluster demo-cluster --service fastapi-service --force --region $AWS_REGION
aws ecs delete-service --cluster demo-cluster --service mysql-service --force --region $AWS_REGION
aws ecs delete-cluster --cluster demo-cluster --region $AWS_REGION

aws codepipeline delete-pipeline --name demo-app-pipeline --region $AWS_REGION
aws codebuild delete-project --name demo-fastapi-build --region $AWS_REGION
aws codebuild delete-project --name demo-mysql-build --region $AWS_REGION
aws events remove-targets --rule demo-app-codecommit-trigger --ids 1 --region $AWS_REGION
aws events delete-rule --name demo-app-codecommit-trigger --region $AWS_REGION
aws codecommit delete-repository --repository-name demo-app --region $AWS_REGION

aws ecr delete-repository --repository-name fastapi-app --force --region $AWS_REGION
aws ecr delete-repository --repository-name mysql-app --force --region $AWS_REGION

aws secretsmanager delete-secret --secret-id demo/db-credentials \
  --force-delete-without-recovery --region $AWS_REGION
aws ssm delete-parameters --region $AWS_REGION \
  --names /demo/DB_HOST /demo/DB_PORT /demo/APP_NAME /demo/MYSQL_DATABASE /demo/MYSQL_USER

# Look up these two IDs first if you don't have them handy:
#   aws servicediscovery list-services --query 'Services[].Id'
#   aws servicediscovery list-namespaces --query 'Namespaces[].Id'
aws servicediscovery delete-service --id <SD_SERVICE_ID> --region $AWS_REGION
aws servicediscovery delete-namespace --id <NAMESPACE_ID> --region $AWS_REGION

aws s3 rm s3://demo-app-pipeline-artifacts-$AWS_ACCOUNT_ID --recursive
aws s3api delete-bucket --bucket demo-app-pipeline-artifacts-$AWS_ACCOUNT_ID --region $AWS_REGION

aws iam delete-role-policy --role-name demo-ecs-task-execution-role --policy-name demo-secrets-access
aws iam detach-role-policy --role-name demo-ecs-task-execution-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy
aws iam delete-role --role-name demo-ecs-task-execution-role
aws iam delete-role-policy --role-name demo-codebuild-role --policy-name demo-codebuild-policy
aws iam delete-role --role-name demo-codebuild-role
aws iam delete-role-policy --role-name demo-codepipeline-role --policy-name demo-codepipeline-policy
aws iam delete-role --role-name demo-codepipeline-role
aws iam delete-role-policy --role-name demo-eventbridge-pipeline-role --policy-name demo-start-pipeline
aws iam delete-role --role-name demo-eventbridge-pipeline-role

aws logs delete-log-group --log-group-name /ecs/demo-fastapi --region $AWS_REGION
aws logs delete-log-group --log-group-name /ecs/demo-mysql --region $AWS_REGION

# Look up these two group IDs first if you don't have them handy:
#   aws ec2 describe-security-groups --filters Name=group-name,Values=demo-fastapi-sg,demo-mysql-sg --query 'SecurityGroups[].GroupId'
aws ec2 delete-security-group --group-id <FASTAPI_SG> --region $AWS_REGION
aws ec2 delete-security-group --group-id <MYSQL_SG> --region $AWS_REGION
```

## Reference: what each AWS resource in this project is for

| Resource | Purpose |
|---|---|
| ECR repos (`fastapi-app`, `mysql-app`) | Private Docker registry for the two images |
| Secrets Manager secret (`demo/db-credentials`) | The one place actual passwords live |
| SSM Parameter Store (`/demo/*`) | Non-sensitive config, injected the same way as secrets |
| ECS cluster (`demo-cluster`) | Logical grouping for the Fargate services |
| ECS services (`fastapi-service`, `mysql-service`) | Keep the right number of tasks running, roll out new versions |
| ECS task execution role | What ECS uses to fetch secrets/parameters/images/logs on the task's behalf |
| Cloud Map namespace (`demo.local`) | Private DNS so fastapi can find mysql by name, not IP |
| Security groups | Firewall rules — who can talk to whom, on which port |
| CodeCommit repo (`demo-app`) | Git source of truth |
| CodeBuild projects | Build each image, push to ECR |
| CodePipeline | Orchestrates source → build → deploy |
| EventBridge rule | Starts the pipeline automatically on push to `main` |
| S3 artifact bucket | Hand-off point between pipeline stages |
