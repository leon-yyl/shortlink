// =====================================================================
// Jenkins 声明式流水线：检出 → 语法检查 → 构建 → 推送 → 手动确认部署
//
// 前提：
//   1. Jenkins 装在宿主机上（不是容器里）
//   2. jenkins 用户已加入 docker 组
//   3. 代码仓库与镜像仓库要配套，见下面 REGISTRY_HOST
// =====================================================================

pipeline {
    agent any

    environment {
        // ------------------------------------------------------------------
        // 镜像仓库主机，按你的代码托管平台选一个：
        //   GitHub   -> 'ghcr.io'
        //   GitLab   -> 'registry.gitlab.com'
        //   本地仓库  -> '127.0.0.1:5000'
        // ------------------------------------------------------------------
        REGISTRY_HOST = 'ghcr.io'

        // 仓库路径：<平台>/<用户名>/<项目名>
        // GitHub 的用户名要用全小写（ghcr 的要求）
        REGISTRY      = "${REGISTRY_HOST}/leon-yyl/shortlink"

        IMAGE_TAG     = "${REGISTRY}:${env.GIT_COMMIT.take(8)}"
        IMAGE_LATEST  = "${REGISTRY}:latest"

        // 部署目录：不是 $HOME，是实际跑着 compose 的那个目录
        DEPLOY_DIR    = '/home/yyl/shortlink'
    }

    options {
        timestamps()                                   // 每行日志带时间
        timeout(time: 20, unit: 'MINUTES')             // 防止卡死占用执行器
        buildDiscarder(logRotator(numToKeepStr: '10')) // 只留最近 10 次构建
        disableConcurrentBuilds()                      // 不允许并发部署
    }

    stages {
        stage('检出代码') {
            steps {
                checkout scm
                sh 'git log -1 --oneline'
            }
        }

        stage('语法检查') {
            steps {
                // 最便宜的一道门，几秒出结果，先挡住明显错误
                sh 'python3 -m py_compile app.py'
                sh 'echo "✅ 语法检查通过"'
            }
        }

        stage('构建镜像') {
            steps {
                sh 'docker build -t "$IMAGE_TAG" -t "$IMAGE_LATEST" .'
                sh 'docker image ls "$REGISTRY" || true'
            }
        }

        stage('推送镜像') {
            steps {
                withCredentials([usernamePassword(
                    credentialsId: 'docker-registry',
                    usernameVariable: 'REG_USER',
                    passwordVariable: 'REG_PASS'
                )]) {
                    sh 'echo "$REG_PASS" | docker login -u "$REG_USER" --password-stdin "$REGISTRY_HOST"'
                    sh 'docker push "$IMAGE_TAG"'
                    sh 'docker push "$IMAGE_LATEST"'
                }
            }
        }

        stage('部署') {
            steps {
                // 人工确认：生产发布不能代码一合就上线
                input message: '确认部署到生产环境？', ok: '部署'

                sh '''
                    cd "$DEPLOY_DIR"
                    APP_IMAGE="$IMAGE_TAG" docker compose up -d --no-deps app
                    echo "等待应用就绪"
                    sleep 20
                    docker compose ps app
                    curl -fsS http://127.0.0.1/healthz
                    echo "✅ 部署完成 $IMAGE_TAG"
                '''
            }
        }
    }

    post {
        success {
            echo "流水线成功，镜像：${IMAGE_TAG}"
        }
        failure {
            echo "流水线失败：请查看上面第一个标红的步骤"
        }
        always {
            // 顺手清理 24 小时前的旧镜像，避免磁盘被构建产物吃满
            sh 'docker image prune -f --filter "until=24h" || true'
        }
    }
}
