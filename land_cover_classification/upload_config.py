"""滑坡成果推送的部署配置，仅供可信内网使用。"""

DEBUG = True
TEST_BASE_URL = "http://192.168.38.58:8100"
PROD_BASE_URL = "http://192.168.186.104:8100"
BASE_URL = TEST_BASE_URL if DEBUG else PROD_BASE_URL
LOGIN_SIGN = "smart3d_shp_push_2026"

LOGIN_PATH = "/s3dm-sys-user/systemLogin"
TREE_PATH = "/s3dm-sys-user/projectManagement/project/tree"
UPLOAD_PATH = "/api-trading/shpPush/landslide"

LOGIN_TIMEOUT_MS = 15000
TREE_TIMEOUT_MS = 30000
UPLOAD_TIMEOUT_MS = 300000
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
