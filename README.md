# FastAPI + MySQL on ECS Fargate — Secrets Injection & CI/CD

Small reference project I put together to nail down one pattern before using
it on a real service: keep the app's config-reading code identical whether
it's running on my laptop or in ECS, and stop secrets from ever touching a
`.env` file that could get committed by mistake.

Two services:

- `fastapi-app` — a small CRUD API (`/items`) on top of MySQL, plus
  `/health`, `/config-check`, `/db-check` so I can actually see where
  config came from instead of guessing.
- `mysql-app` — MySQL 8.0 with a seed table, see the note below on why this
  is here instead of RDS.

Locally it's `docker compose up`, config comes from `.env`. In ECS Fargate,
the exact same variable names get set by ECS itself, pulled from Secrets
Manager and SSM Parameter Store. The app code doesn't know which situation
it's in — it just reads `os.environ` and trusts whatever's there.

There's also a CI/CD pipeline wired up on top: push to `main`, AWS builds
both images and redeploys, no manual `docker push` needed after the first
setup.

### Why MySQL is a container here, not RDS

Don't copy this bit into anything real without thinking about it first. I
ran MySQL as its own Fargate task purely so the whole stack — app,
database, secrets, networking, pipeline — could be demoed as containers
without needing an RDS instance provisioned first.

For an actual production service I'd use RDS (or Aurora) instead:

- Fargate storage is ephemeral. Task restarts — crash, deploy, whatever —
  and the data's gone. I'm fine with that here; you shouldn't be for real
  data.
- RDS gets you backups, point-in-time restore, Multi-AZ, patching, all
  managed. A bare container gets you none of that.
- If you run your own MySQL container you're now on the hook for
  replication and backups yourself. That's not a good use of anyone's time
  when RDS exists.

Everything else in this doc — secrets injection, service discovery, the
pipeline — works the same if you swap `mysql-app` for an RDS endpoint.
Only `DB_HOST` changes.

## Architecture at a glance

Locally it's just `docker compose up` — two containers, talking over the
compose network, config from `.env`.

In AWS it's two ECS Fargate services in the same VPC:

- `fastapi-service` — public IP, port 8000, this is what you actually curl.
- `mysql-service` — no public IP, only reachable from `fastapi-service` on
  3306. Registered in Cloud Map as `mysql.demo.local` so fastapi finds it
  by name instead of chasing a private IP that changes on every restart.

Both pull config the same way — non-secret stuff from SSM Parameter Store,
credentials from Secrets Manager, injected into the container's environment
by ECS before the process even starts.

Deploy path: push to `main` on CodeCommit, an EventBridge rule kicks off
CodePipeline, two CodeBuild jobs run in parallel (one per image), build and
push to ECR, then two ECS deploy actions roll the new image out to each
service.

## How the config actually resolves

Open [`fastapi-app/app/config.py`](fastapi-app/app/config.py). Every setting
is read the same way, once, no matter where this runs:

```python
DB_HOST: str = os.environ.get("DB_HOST", "localhost")
DB_USER: str = os.environ.get("DB_USER", "demo")
DB_PASSWORD: str = os.environ.get("DB_PASSWORD", "")
```

The app never checks "am I local or in ECS." What changes is who fills
`os.environ` before that line runs.

Locally, there's a small block at the top of `config.py` that loads `.env`
if it finds one:

```python
_ENV_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
if os.path.exists(_ENV_FILE):
    load_dotenv(_ENV_FILE)
```

`docker-compose.yml` points each container at its own `.env`
(`fastapi-app/.env`, `mysql-app/.env`). The image never ships a `.env` file
— it's excluded in `.dockerignore` — so this block only ever fires when
you're running via `docker compose` yourself.

In ECS there's no `.env` to find, so that block just does nothing. Instead
the task definition tells ECS to go fetch specific values from Secrets
Manager and Parameter Store and drop them into the container's environment
before your process starts. Your code never talks to AWS directly for this
— it just finds `os.environ["DB_PASSWORD"]` already sitting there:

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

Two sources, same mechanism:

- A Secrets Manager ARN ending in `:KEY::` pulls one key out of a JSON
  secret. `demo/db-credentials` holds `DB_USER`, `DB_PASSWORD`, `DB_NAME`,
  and `MYSQL_ROOT_PASSWORD` together as one blob.
- An SSM Parameter Store ARN pulls a single named parameter.

Hit `GET /config-check` on a running instance and it tells you plainly
which source it used, so you're not just trusting this write-up.

### SSM: `String` vs `SecureString`

The parameters this project uses (`DB_HOST`, `DB_PORT`, `APP_NAME`, etc.)
are plain `String` because none of them are actually sensitive — a
hostname, a port, a label.

If you're adding something that is sensitive, use `SecureString` instead:

```bash
aws ssm put-parameter \
  --name "/demo/SOME_SENSITIVE_VALUE" \
  --value "..." \
  --type SecureString
```

That gets encrypted at rest with KMS (`alias/aws/ssm` by default). No code
changes needed either way — ECS resolves both types through the same
`valueFrom` field and hands your container a plain env var regardless. Only
extra requirement: if you point it at your own KMS key instead of the
AWS-managed one, the task execution role also needs `kms:Decrypt` on it.

## Layout

```
fastapi-app/          FastAPI service
  app/
    main.py             routes: /health, /config-check, /db-check, /items
    db.py                SQLAlchemy engine + session
    config.py            reads os.environ, loads .env locally only
    models.py             Item table
    schemas.py             request/response models
  Dockerfile
  requirements.txt
  .env.example          copy to .env for local runs
mysql-app/             MySQL 8.0 image, demo purposes (see above)
  Dockerfile
  init.sql               items table + two seed rows
  .env.example
docker-compose.yml     local dev, both containers wired together
infra/                  IAM policy templates, ECS task definitions
buildspec-fastapi.yml  CodeBuild: build + push fastapi image
buildspec-mysql.yml    CodeBuild: build + push mysql image
pipeline/
  codepipeline.json      the CodePipeline definition
```

---

## Part 1 — Run it locally

Docker Desktop running, nothing else needed.

```bash
cp fastapi-app/.env.example fastapi-app/.env
cp mysql-app/.env.example mysql-app/.env

docker compose up --build
```

Wait for `demo-mysql` to go healthy, then:

```bash
curl http://localhost:8000/health
curl http://localhost:8000/config-check    # should say: ".env file (local)"
curl http://localhost:8000/items
curl -X POST http://localhost:8000/items \
  -H "Content-Type: application/json" \
  -d '{"name":"Test Item","description":"local test","price":9.99}'
```

`docker compose down` when you're done.

---

## Part 2 — Building this in AWS

Everything below is AWS CLI, on purpose — I'd rather have a command I can
read and re-run than a console click I have to remember later. Set these
once per shell session:

```bash
export AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export AWS_REGION=ap-south-1          # swap for wherever you're deploying
export REGISTRY=$AWS_ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com
```

Everything from here on assumes those three are exported. New terminal,
re-export them.

### Step 1 — ECR repos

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

### Step 3 — The secret and the parameters

One JSON secret for anything sensitive, plain parameters for everything
that isn't.

```bash
# change these sample passwords before this touches anything real
aws secretsmanager create-secret \
  --name demo/db-credentials \
  --description "Demo DB credentials for FastAPI+MySQL ECS Fargate demo" \
  --secret-string '{"DB_USER":"demo","DB_PASSWORD":"ChangeMe123!","DB_NAME":"demo","MYSQL_ROOT_PASSWORD":"ChangeMeToo456!"}' \
  --region $AWS_REGION

aws ssm put-parameter --name "/demo/DB_HOST" --value "mysql.demo.local" --type String --region $AWS_REGION
aws ssm put-parameter --name "/demo/DB_PORT" --value "3306" --type String --region $AWS_REGION
aws ssm put-parameter --name "/demo/APP_NAME" --value "fastapi-demo-ecs" --type String --region $AWS_REGION
aws ssm put-parameter --name "/demo/MYSQL_DATABASE" --value "demo" --type String --region $AWS_REGION
aws ssm put-parameter --name "/demo/MYSQL_USER" --value "demo" --type String --region $AWS_REGION
```

Windows/Git Bash gotcha I hit while setting this up: Git Bash rewrites
leading-slash paths like `/demo/DB_HOST` into a Windows filesystem path
before the AWS CLI even sees them, so the command fails with a confusing
"must be a fully qualified name" error. Prefix with `MSYS_NO_PATHCONV=1` if
you hit that.

Why split it this way — Secrets Manager charges per secret per month and
gives you rotation, so it's for actual credentials. Parameter Store's
`String` tier is free and fine for config that isn't sensitive. Reach for
`SecureString` (above) for stuff that's sensitive but doesn't need
rotation.

### Step 4 — IAM role for ECS to pull those secrets

ECS can't read your secrets by default. This is the task execution role —
what ECS itself uses to fetch config on the task's behalf at startup. Not
the same thing as a task role, which is what your app code would use if it
called AWS APIs directly (this app doesn't, so we don't need one).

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

# AWS-managed baseline every ECS task needs — pull images, write logs
aws iam attach-role-policy \
  --role-name demo-ecs-task-execution-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy

# and the specific stuff: this one secret, these specific parameters,
# permission to create the two log groups this app writes to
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

Notice the `Resource` fields are scoped to this one secret and this one
parameter path, not `*`. If this task ever gets compromised, its
permissions don't extend to anything else in the account.

### Step 5 — Networking: cluster, security groups, service discovery

Two tasks need to find each other without hardcoded IPs (Fargate hands out
a new private IP on every restart), and a firewall rule that only lets the
right traffic through.

```bash
# the cluster is just a logical grouping, free to create and free to leave empty
aws ecs create-cluster --cluster-name demo-cluster --region $AWS_REGION

# default VPC + its subnets (swap in your own VPC ID if you're not using default)
VPC_ID=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true \
  --query 'Vpcs[0].VpcId' --output text --region $AWS_REGION)
SUBNET_IDS=$(aws ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC_ID" \
  --query 'Subnets[].SubnetId' --output text --region $AWS_REGION | tr '\t' ',')

# mysql only reachable from fastapi, nothing else
MYSQL_SG=$(aws ec2 create-security-group --group-name demo-mysql-sg \
  --description "Allow MySQL from fastapi SG only" --vpc-id $VPC_ID \
  --region $AWS_REGION --query 'GroupId' --output text)

# fastapi is the public-facing one, open on 8000
FASTAPI_SG=$(aws ec2 create-security-group --group-name demo-fastapi-sg \
  --description "Allow 8000 from internet" --vpc-id $VPC_ID \
  --region $AWS_REGION --query 'GroupId' --output text)

aws ec2 authorize-security-group-ingress --group-id $FASTAPI_SG \
  --protocol tcp --port 8000 --cidr 0.0.0.0/0 --region $AWS_REGION

# the actual rule that matters: mysql only accepts 3306 from something
# wearing the fastapi security group, not from any particular IP
aws ec2 authorize-security-group-ingress --group-id $MYSQL_SG \
  --protocol tcp --port 3306 --source-group $FASTAPI_SG --region $AWS_REGION
```

Now the DNS piece, Cloud Map — this is what lets fastapi find mysql by a
stable name instead of an IP that changes on every restart:

```bash
# private DNS namespace, only resolves inside this VPC
NS_OP=$(aws servicediscovery create-private-dns-namespace \
  --name demo.local --vpc $VPC_ID --region $AWS_REGION --query 'OperationId' --output text)

sleep 10   # give it a moment, then grab the namespace ID it created
NAMESPACE_ID=$(aws servicediscovery get-operation --operation-id $NS_OP \
  --region $AWS_REGION --query 'Operation.Targets.NAMESPACE' --output text)

# register a "mysql" service in that namespace — ECS keeps this pointed
# at whatever IP the current mysql task actually has
SD_SERVICE_ID=$(aws servicediscovery create-service \
  --name mysql --namespace-id $NAMESPACE_ID \
  --dns-config "NamespaceId=$NAMESPACE_ID,DnsRecords=[{Type=A,TTL=10}]" \
  --health-check-custom-config FailureThreshold=1 \
  --region $AWS_REGION --query 'Service.Id' --output text)
```

What happens at connection time: fastapi reads `DB_HOST` from its
environment (value: `mysql.demo.local`, came from Parameter Store), asks
the OS to resolve it, the VPC's resolver checks Cloud Map, finds whatever
IP is currently registered, hands it back. The security group rule from
above is what lets the TCP connection actually go through once it has that
address.

### Step 6 — Log groups

Creating these upfront means the task execution role doesn't need
`logs:CreateLogGroup` at all — fewer permissions, one less way for a task
to fail at startup.

```bash
aws logs create-log-group --log-group-name "/ecs/demo-fastapi" --region $AWS_REGION
aws logs create-log-group --log-group-name "/ecs/demo-mysql" --region $AWS_REGION
```

### Step 7 — Register the task definitions

A task definition is the blueprint — image, CPU/memory, env vars, secrets,
log group. The files under `infra/` and `pipeline/` in this repo are
templates: they use the literal text `AWS_ACCOUNT_ID` and `AWS_REGION`
instead of a real account number, so nobody's account ID sits in git
history by accident. Render them with your real values first:

```bash
sed -e "s/AWS_ACCOUNT_ID/$AWS_ACCOUNT_ID/g" -e "s/AWS_REGION/$AWS_REGION/g" \
  infra/task-def-fastapi.json > /tmp/task-def-fastapi.json
sed -e "s/AWS_ACCOUNT_ID/$AWS_ACCOUNT_ID/g" -e "s/AWS_REGION/$AWS_REGION/g" \
  infra/task-def-mysql.json > /tmp/task-def-mysql.json

aws ecs register-task-definition --cli-input-json file:///tmp/task-def-mysql.json --region $AWS_REGION
aws ecs register-task-definition --cli-input-json file:///tmp/task-def-fastapi.json --region $AWS_REGION
```

Both sized at 0.25 vCPU / 0.5 GB — smallest Fargate size there is. This is
a demo, not something sized for real traffic.

### Step 8 — Create the two ECS services

A service is what actually keeps a task alive, restarts it on crash, and
later is what the pipeline updates on every deploy. Create mysql first
since fastapi expects to find it already there:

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

That `--service-registries` flag on mysql-service is the whole trick behind
the Cloud Map setup — it tells ECS to keep that DNS record pointed at
whatever task is currently running.

### Step 9 — Check it's actually working

```bash
aws ecs describe-services --cluster demo-cluster \
  --services fastapi-service mysql-service --region $AWS_REGION \
  --query 'services[].{name:serviceName,running:runningCount,desired:desiredCount}' --output table
```

Once both show `running == desired`, grab the fastapi task's public IP:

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

If `/config-check` says `"ECS injected env vars"` and `/items` returns the
seeded rows, the whole chain works — Secrets Manager, Parameter Store, ECS
injection, Cloud Map, security groups, all of it.

Heads up: the public IP changes every time the task restarts (deploy, crash
recovery, whatever). Put an ALB in front of fastapi-service if you want a
stable address — I skipped that here to keep the bill as close to zero as
possible, so the tradeoff is you look up the IP again after every deploy.

---

## Part 3 — CI/CD

Push to `main`, AWS builds and deploys, no manual step. Three stages:
Source pulls the code, Build runs two CodeBuild jobs in parallel (one per
image), Deploy rolls each image out to its ECS service.

### Step 1 — CodeCommit repo and initial push

```bash
aws codecommit create-repository --repository-name demo-app \
  --repository-description "FastAPI + MySQL ECS Fargate demo" --region $AWS_REGION

git init
git remote add origin https://git-codecommit.$AWS_REGION.amazonaws.com/v1/repos/demo-app

# AWS CLI's credential helper instead of a static key/secret in git config —
# generates a short-lived token per push
git config credential.helper '!aws codecommit credential-helper $@'
git config credential.UseHttpPath true

git add -A
git commit -m "Initial commit"
git branch -M main
git push -u origin main
```

If `git push` just hangs with no output — on Windows, Git Credential
Manager (`credential.helper=manager` from the system gitconfig) can
intercept the request before your override runs and silently wait for an
interactive prompt that never shows up headlessly. Ran into this myself.
Fix: `git config --unset-all credential.helper`, then re-add only the AWS
one as above.

### Step 2 — S3 bucket for pipeline artifacts

CodePipeline needs somewhere to pass files between stages.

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

Same idea as before — each service gets its own role, scoped tight.

CodeBuild needs: pull source, push images to ECR, write logs, read/write
the artifact bucket.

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

CodePipeline needs: read the artifact bucket, read from CodeCommit, kick
off CodeBuild runs, update ECS services.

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

### Step 4 — CodeBuild projects

One per image, each using its matching `buildspec-*.yml` — builds, pushes
to ECR, writes `imagedefinitions.json` so the Deploy stage knows which tag
to roll out.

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

`privilegedMode=true` because building a Docker image inside CodeBuild
means Docker-in-Docker.

### Step 5 — The pipeline itself

`pipeline/codepipeline.json` is a template too, same deal as Step 7 in Part 2:

```bash
sed "s/AWS_ACCOUNT_ID/$AWS_ACCOUNT_ID/g" pipeline/codepipeline.json > /tmp/codepipeline.json
aws codepipeline create-pipeline --cli-input-json file:///tmp/codepipeline.json --region $AWS_REGION
```

Both build actions run in parallel (same `runOrder`), same for both deploy
actions — a change to either service builds and deploys independently
without waiting on the other one.

### Step 6 — Wire up the trigger

The pipeline as created only runs when something tells it to. This
EventBridge rule watches CodeCommit and kicks it off on every push to
`main`.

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

Watch it:

```bash
aws codepipeline get-pipeline-state --name demo-app-pipeline --region $AWS_REGION \
  --query 'stageStates[].{stage:stageName,status:latestExecution.status}' --output table
```

When Deploy shows `Succeeded`, both services are running the image that was
just built — task definition revision number should have gone up:

```bash
aws ecs describe-services --cluster demo-cluster --services fastapi-service mysql-service \
  --region $AWS_REGION --query 'services[].{name:serviceName,taskDef:taskDefinition}' --output table
```

---

## Cost

Nothing here is free but nothing's expensive at this scale either. The
real cost is Fargate compute, billed only while tasks are running.
Everything else is small flat fees or usage-based pennies.

To kill the biggest cost without losing the setup, scale the services to
zero or delete them — task definitions, images, pipeline, secrets all stay
put for a fast redeploy later:

```bash
aws ecs update-service --cluster demo-cluster --service fastapi-service --desired-count 0 --region $AWS_REGION
aws ecs update-service --cluster demo-cluster --service mysql-service --desired-count 0 --region $AWS_REGION

# once both show runningCount: 0
aws ecs delete-service --cluster demo-cluster --service fastapi-service --region $AWS_REGION
aws ecs delete-service --cluster demo-cluster --service mysql-service --region $AWS_REGION
```

Redeploying later is just re-running Step 8 of Part 2 — task definitions,
IAM roles, secrets, images are all still there waiting.

Still costs something with zero services running: the Secrets Manager
secret (flat monthly fee whether it's read or not), CodePipeline (small
flat fee per active pipeline), and storage for ECR/S3/CloudWatch (small,
usage-based). Cluster, task definitions, Cloud Map namespace, parameter
store values, IAM roles, security groups — all free to just leave sitting
there.

## Full teardown

Services first, then whatever references them, then the foundational
stuff:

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

# grab these two IDs first if you don't have them handy:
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

# grab these two group IDs first if you don't have them handy:
#   aws ec2 describe-security-groups --filters Name=group-name,Values=demo-fastapi-sg,demo-mysql-sg --query 'SecurityGroups[].GroupId'
aws ec2 delete-security-group --group-id <FASTAPI_SG> --region $AWS_REGION
aws ec2 delete-security-group --group-id <MYSQL_SG> --region $AWS_REGION
```

## What each piece is for, quick reference

| Resource | Purpose |
|---|---|
| ECR repos (`fastapi-app`, `mysql-app`) | private registry for the two images |
| Secrets Manager secret (`demo/db-credentials`) | the one place actual passwords live |
| SSM Parameter Store (`/demo/*`) | non-sensitive config, injected the same way as secrets |
| ECS cluster (`demo-cluster`) | logical grouping for the Fargate services |
| ECS services (`fastapi-service`, `mysql-service`) | keep tasks running, roll out new versions |
| ECS task execution role | what ECS uses to fetch secrets/params/images/logs for the task |
| Cloud Map namespace (`demo.local`) | private DNS so fastapi can find mysql by name |
| Security groups | who can talk to whom, on which port |
| CodeCommit repo (`demo-app`) | git source of truth |
| CodeBuild projects | build each image, push to ECR |
| CodePipeline | source → build → deploy |
| EventBridge rule | starts the pipeline on push to `main` |
| S3 artifact bucket | hand-off between pipeline stages |
