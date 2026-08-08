# Python

## CD into backend folder
CD backend

## Create virtual environment
python -m venv .venv

## Activate the virtual environment
.venv\Scripts\Activate.ps1

## Install dependencies in the requirements.txt
pip install -r requirements.txt

## Update your requirements.txt file with the new dependencies you just installed
pip freeze > requirements.txt

## To run the API locally from the system root folder:
python -m uvicorn backend.api.app:app --reload

## To run the API locally from the backend folder:
python -m uvicorn api.app:app --reload
or ./_start-api.ps1

## To see the health check, in a browser run:
http://localhost:8000/health


--------------------------------------------------------------------------------

# SAM
SAM stands for Serverless Application Model.

It's an AWS open-source framework that simplifies defining and deploying serverless applications. 

It extends CloudFormation with shorthand syntax specifically for serverless resources — so instead of writing hundreds of lines of raw CloudFormation YAML to define a Lambda + API Gateway + IAM roles, you write a concise template.yaml like the one in your project.

Under the hood, SAM transforms your template into full CloudFormation and handles the deployment. It also provides the SAM CLI for local testing (sam local start-api) and building/deploying (sam build / sam deploy).

## To install the SAM CLI
Download the installer from: https://github.com/aws/aws-sam-cli/releases/latest/download/AWS_SAM_CLI_64_PY3.msi

Run the .msi and follow the prompts

Open a new PowerShell window and verify with: 
sam --version

## To deploy using the SAM CLI
### 1) Build
cd infrastructure
sam build

### 2) Deploy
sam deploy --guided

The --guided flag walks you through a one-time setup wizard that asks for:

Stack name (e.g. rv-deal-underwriter)
AWS region
The UserPoolArn parameter value (your Cognito User Pool ARN)
Whether to save these answers to samconfig.toml so future deploys just need sam deploy

### Prerequisites — make sure you have:
AWS credentials configured (aws configure or an active SSO session)
SAM CLI installed (sam --version)
After the first guided deploy, subsequent deploys are just sam deploy from the infrastructure/ directory.