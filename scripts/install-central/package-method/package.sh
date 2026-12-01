#!/bin/bash
#
# Open ACE - AI Computing Explorer - Package Script
#
# This script creates a package with version and date in the filename.
#
# Usage:
#   ./package.sh                    # Use version from VERSION file
#   ./package.sh --version 1.2.0    # Specify version
#   ./package.sh --force-download   # Force re-download dependencies
#   ./package.sh --generate-schema  # Generate schema.sql from pg_dump
#   ./package.sh --help             # Show help
#

set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Script directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/../../.." && pwd)"
DIST_DIR="$PROJECT_DIR/dist"

# Check and install required dependencies
check_and_install_deps() {
    local missing_deps=()
    local has_pip=false

    # Check for pip (pip3 or pip)
    if command -v pip3 &>/dev/null; then
        has_pip=true
    elif command -v pip &>/dev/null; then
        has_pip=true
    fi

    if [ "$has_pip" = false ]; then
        missing_deps+=("pip")
    fi

    # Check for tar
    if ! command -v tar &>/dev/null; then
        missing_deps+=("tar")
    fi

    # If no missing dependencies, return
    if [ ${#missing_deps[@]} -eq 0 ]; then
        return 0
    fi

    echo -e "${YELLOW}Missing required dependencies: ${missing_deps[*]}${NC}"
    echo -e "${YELLOW}Attempting to install missing dependencies...${NC}"

    # Detect OS and install accordingly
    if [[ "$OSTYPE" == "darwin"* ]]; then
        # macOS - use Homebrew
        if ! command -v brew &>/dev/null; then
            echo -e "${RED}Homebrew not found. Please install Homebrew first:${NC}"
            echo "  /bin/bash -c \"\$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)\""
            exit 1
        fi

        for dep in "${missing_deps[@]}"; do
            case $dep in
                pip)
                    echo -e "${YELLOW}Installing Python (includes pip)...${NC}"
                    brew install python
                    ;;
                tar)
                    echo -e "${YELLOW}Installing gnu-tar...${NC}"
                    brew install gnu-tar
                    # Add gnu-tar to PATH if needed
                    if ! command -v tar &>/dev/null; then
                        export PATH="/opt/homebrew/opt/gnu-tar/libexec/gnubin:/usr/local/opt/gnu-tar/libexec/gnubin:$PATH"
                    fi
                    ;;
            esac
        done
    elif [[ "$OSTYPE" == "linux-gnu"* ]]; then
        # Linux - use apt, yum, or dnf
        if command -v apt-get &>/dev/null; then
            echo -e "${YELLOW}Detected apt-based system${NC}"
            sudo apt-get update -qq
            for dep in "${missing_deps[@]}"; do
                case $dep in
                    pip)
                        echo -e "${YELLOW}Installing python3-pip...${NC}"
                        sudo apt-get install -y python3-pip python3-venv
                        ;;
                    tar)
                        echo -e "${YELLOW}Installing tar...${NC}"
                        sudo apt-get install -y tar
                        ;;
                esac
            done
        elif command -v yum &>/dev/null; then
            echo -e "${YELLOW}Detected yum-based system${NC}"
            for dep in "${missing_deps[@]}"; do
                case $dep in
                    pip)
                        echo -e "${YELLOW}Installing python3-pip...${NC}"
                        sudo yum install -y python3-pip
                        ;;
                    tar)
                        echo -e "${YELLOW}Installing tar...${NC}"
                        sudo yum install -y tar
                        ;;
                esac
            done
        elif command -v dnf &>/dev/null; then
            echo -e "${YELLOW}Detected dnf-based system${NC}"
            for dep in "${missing_deps[@]}"; do
                case $dep in
                    pip)
                        echo -e "${YELLOW}Installing python3-pip...${NC}"
                        sudo dnf install -y python3-pip
                        ;;
                    tar)
                        echo -e "${YELLOW}Installing tar...${NC}"
                        sudo dnf install -y tar
                        ;;
                esac
            done
        else
            echo -e "${RED}Unsupported Linux distribution. Please install manually:${NC}"
            echo "  pip:  pip3 or pip command"
            echo "  tar:  tar command"
            exit 1
        fi
    else
        echo -e "${RED}Unsupported OS: $OSTYPE${NC}"
        echo "Please install manually:"
        echo "  pip:  pip3 or pip command"
        echo "  tar:  tar command"
        exit 1
    fi

    # Verify installation
    local still_missing=()
    if ! command -v pip3 &>/dev/null && ! command -v pip &>/dev/null; then
        still_missing+=("pip")
    fi
    if ! command -v tar &>/dev/null; then
        still_missing+=("tar")
    fi

    if [ ${#still_missing[@]} -gt 0 ]; then
        echo -e "${RED}Failed to install: ${still_missing[*]}${NC}"
        exit 1
    fi

    echo -e "${GREEN}All dependencies installed successfully!${NC}"
}

# Run dependency check
check_and_install_deps

# Force re-download dependencies
FORCE_DOWNLOAD=false

# Get version from git commit hash and date (same format as web UI)
# Format: commit_hash (MM-DD HH:MM:SS)
get_git_version() {
    local commit_hash commit_date
    commit_hash=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")
    commit_date=$(git log -1 --format=%cd --date=format:%m-%d_%H-%M-%S 2>/dev/null || echo "unknown")
    echo "${commit_hash}-${commit_date}"
}

# Get version for VERSION file (same format as server.py displays)
# Format: commit_hash (MM-DD HH:MM:SS)
get_git_version_for_file() {
    local commit_hash commit_date
    commit_hash=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")
    commit_date=$(git log -1 --format=%cd --date=format:%m-%d\ %H:%M:%S 2>/dev/null || echo "unknown")
    echo "${commit_hash} (${commit_date})"
}

# Default version from git
VERSION=$(get_git_version)

# Parse arguments
GENERATE_SCHEMA=false
while [[ $# -gt 0 ]]; do
    case $1 in
        --version|-v)
            VERSION="$2"
            shift 2
            ;;
        --force-download|-f)
            FORCE_DOWNLOAD=true
            shift
            ;;
        --generate-schema|-g)
            GENERATE_SCHEMA=true
            shift
            ;;
        --help|-h)
            echo "Open ACE - Package Script"
            echo ""
            echo "Usage: $0 [OPTIONS]"
            echo ""
            echo "Options:"
            echo "  --version, -v VERSION   Specify version (default: from git commit)"
            echo "  --force-download, -f    Force re-download dependencies"
            echo "  --generate-schema, -g   Generate schema.sql from pg_dump (requires PostgreSQL)"
            echo "  --help, -h              Show this help message"
            echo ""
            echo "Output:"
            echo "  Creates: dist/open-ace-{VERSION}.tar.gz"
            echo ""
            exit 0
            ;;
        *)
            echo -e "${RED}Unknown option: $1${NC}"
            exit 1
            ;;
    esac
done

# Package name (version already includes date from git)
PACKAGE_NAME="open-ace-${VERSION}"
ARCHIVE_NAME="${PACKAGE_NAME}.tar.gz"

echo -e "${GREEN}========================================${NC}"
echo -e "${GREEN}  Open ACE - Package Builder${NC}"
echo -e "${GREEN}========================================${NC}"
echo ""
echo "Version: $VERSION"
echo "Project: $PROJECT_DIR"
echo ""

# Create dist directory
mkdir -p "$DIST_DIR"

# Files and directories to include (VERSION is created dynamically during packaging)
INCLUDE_ITEMS=(
    "cli.py"
    "server.py"
    "README.md"
    "CHANGELOG.md"
    "requirements.txt"
    "alembic.ini"
    "docker-compose.yml"
    "Dockerfile"
    "docker-entrypoint.sh"
    "config"
    "scripts"
    "static"
    "app"
    "migrations"
    "docs"
    "schema"
    "remote-agent"
)

# Files to exclude from scripts directory
SCRIPT_EXCLUDES=(
    "__pycache__"
    "*.pyc"
    "*.pyo"
    ".DS_Store"
    "package.sh"
    "manage.py"
)

# Files to exclude from static directory
STATIC_EXCLUDES=(
    "node_modules"
    "*.log"
)

# ============================================
# Generate database schema
# ============================================
if [ "$GENERATE_SCHEMA" = true ]; then
    echo -e "${YELLOW}Generating database schema...${NC}"
    if [ -f "$PROJECT_DIR/scripts/generate_schema.py" ]; then
        cd "$PROJECT_DIR"
        python3 scripts/generate_schema.py
        if [ -f "$PROJECT_DIR/schema/schema-postgres.sql" ] && [ -f "$PROJECT_DIR/schema/schema-sqlite.sql" ]; then
            echo -e "${GREEN}Database schema generated successfully${NC}"
        else
            echo -e "${YELLOW}Warning: Schema generation may have failed. Check schema directory.${NC}"
        fi
    else
        echo -e "${YELLOW}Warning: generate_schema.py not found, skipping schema generation${NC}"
    fi
else
    echo -e "${YELLOW}Skipping schema generation (use --generate-schema to enable)${NC}"
fi

# ============================================
# Build frontend (React app)
# ============================================
echo -e "${YELLOW}Building frontend...${NC}"
FRONTEND_DIR="$PROJECT_DIR/frontend"
if [ -d "$FRONTEND_DIR" ]; then
    # Check if npm is available, install if not
    if ! command -v npm &> /dev/null; then
        echo -e "${BLUE}npm not found, installing Node.js 22.x via NodeSource...${NC}"
        if [ "$EUID" -eq 0 ]; then
            # Running as root, can install
            # Use NodeSource to get latest Node.js 22.x (not system packages which may be outdated)
            if command -v dnf &> /dev/null || command -v yum &> /dev/null; then
                # Rocky Linux/CentOS/RHEL - use NodeSource RPM repo
                curl -fsSL https://rpm.nodesource.com/setup_22.x | bash -
                if command -v dnf &> /dev/null; then
                    dnf install -y nodejs
                else
                    yum install -y nodejs
                fi
            elif command -v apt-get &> /dev/null; then
                # Debian/Ubuntu - use NodeSource deb repo
                curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
                apt-get install -y nodejs
            elif [[ "$OSTYPE" == "darwin"* ]]; then
                echo -e "${YELLOW}On macOS, please install Node.js manually:${NC}"
                echo -e "${YELLOW}  brew install node${NC}"
                exit 1
            else
                echo -e "${YELLOW}Cannot install Node.js automatically on this system${NC}"
                echo -e "${YELLOW}Please install Node.js 18+ manually${NC}"
                exit 1
            fi
        else
            echo -e "${YELLOW}Not running as root, cannot install Node.js automatically${NC}"
            echo -e "${YELLOW}Please run with sudo or install Node.js 22.x manually:${NC}"
            echo -e "${YELLOW}Recommended method (NodeSource):${NC}"
            echo -e "${YELLOW}  curl -fsSL https://rpm.nodesource.com/setup_22.x | sudo bash -${NC}"
            echo -e "${YELLOW}  sudo yum install -y nodejs${NC}"
            exit 1
        fi
    fi

    # Verify npm is now available
    if ! command -v npm &> /dev/null; then
        echo -e "${RED}Error: npm installation failed${NC}"
        exit 1
    fi

    # Check Node.js version (qwen-code-webui requires Node.js 20+)
    NODE_VERSION=$(node --version 2>/dev/null | sed 's/v//')
    if [ -n "$NODE_VERSION" ]; then
        NODE_MAJOR=$(echo "$NODE_VERSION" | cut -d. -f1)
        if [ "$NODE_MAJOR" -lt 20 ]; then
            echo -e "${RED}Error: Node.js version $NODE_VERSION is too old${NC}"
            echo -e "${RED}qwen-code-webui requires Node.js 20 or higher${NC}"
            echo -e "${YELLOW}Please upgrade Node.js:${NC}"
            echo ""
            echo -e "${YELLOW}For Rocky Linux/CentOS/RHEL (if yum install fails due to conflicts):${NC}"
            echo -e "${YELLOW}  sudo yum remove -y nodejs npm${NC}"
            echo -e "${YELLOW}  curl -fsSL https://rpm.nodesource.com/setup_22.x | sudo bash -${NC}"
            echo -e "${YELLOW}  sudo yum install -y nodejs${NC}"
            echo ""
            echo -e "${YELLOW}Or use nvm (recommended for multiple Node.js versions):${NC}"
            echo -e "${YELLOW}  curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.39.7/install.sh | bash${NC}"
            echo -e "${YELLOW}  source ~/.bashrc${NC}"
            echo -e "${YELLOW}  nvm install 20${NC}"
            echo -e "${YELLOW}  nvm use 20${NC}"
            exit 1
        fi
        echo -e "${GREEN}Node.js version: v$NODE_VERSION (OK, requires 20+)${NC}"
    fi

    cd "$FRONTEND_DIR"

    # Install/sync dependencies based on lockfile (Issue #3096)
    # Use npm ci to ensure dependencies match package-lock.json exactly.
    # Fallback: if npm ci fails (e.g. offline) and node_modules already
    # exists, warn and continue; if node_modules is missing, abort.
    # Set HUSKY=0 to skip git hooks setup (package directory is not a git repo)
    if [ -f "package-lock.json" ]; then
        echo -e "${BLUE}Syncing frontend dependencies (npm ci)...${NC}"
        if HUSKY=0 npm ci --silent 2>/dev/null || HUSKY=0 npm ci; then
            :
        else
            if [ -d "node_modules" ]; then
                echo -e "${YELLOW}Warning: npm ci failed, continuing with existing node_modules${NC}"
            else
                echo -e "${RED}Error: Frontend dependency installation failed and node_modules is missing${NC}"
                exit 1
            fi
        fi
    else
        echo -e "${BLUE}Installing frontend dependencies (npm install)...${NC}"
        if HUSKY=0 npm install --silent 2>/dev/null || HUSKY=0 npm install; then
            :
        else
            echo -e "${RED}Error: Frontend dependency installation failed${NC}"
            exit 1
        fi
    fi

    # Build frontend
    echo -e "${BLUE}Building frontend with Vite...${NC}"
    # Stamp the packaged commit into the bundle (vite.config.ts __COMMIT_SHA__).
    GIT_COMMIT_SHA="${GIT_COMMIT_SHA:-$(git -C "$PROJECT_DIR" rev-parse HEAD 2>/dev/null || echo dev)}"
    export GIT_COMMIT_SHA
    npm run build 2>/dev/null || npm run build

    if [ -d "$PROJECT_DIR/static/js/dist" ]; then
        echo -e "${GREEN}Frontend built successfully${NC}"
        echo -e "${BLUE}Output: static/js/dist/${NC}"
    else
        echo -e "${YELLOW}Warning: Frontend build output not found at static/js/dist${NC}"
    fi

    cd "$PROJECT_DIR"
else
    echo -e "${YELLOW}Warning: Frontend directory not found at $FRONTEND_DIR${NC}"
fi

echo -e "${YELLOW}Creating package...${NC}"

# Create temporary directory
TEMP_DIR=$(mktemp -d)
PACKAGE_DIR="$TEMP_DIR/$PACKAGE_NAME"
mkdir -p "$PACKAGE_DIR"

# Download Python dependencies to vendor directory
VENDOR_DIR="$PACKAGE_DIR/vendor"
mkdir -p "$VENDOR_DIR"

# Check if we should skip download
SKIP_DOWNLOAD=false
CACHED_VENDOR_DIR="$DIST_DIR/.vendor_cache"
REQUIREMENTS_HASH=""
HASH_FILE="$CACHED_VENDOR_DIR/.requirements_hash"

# Calculate requirements.txt hash
if [ -f "$PROJECT_DIR/requirements.txt" ]; then
    REQUIREMENTS_HASH=$(sha256sum "$PROJECT_DIR/requirements.txt" 2>/dev/null | cut -d' ' -f1 || shasum -a 256 "$PROJECT_DIR/requirements.txt" | cut -d' ' -f1)
fi

# Check if we can use cached vendor directory
if [ "$FORCE_DOWNLOAD" = false ] && [ -f "$PROJECT_DIR/requirements.txt" ]; then
    if [ -d "$CACHED_VENDOR_DIR" ] && [ "$(ls -A $CACHED_VENDOR_DIR/*.whl 2>/dev/null)" ]; then
        cached_pkg_count=$(ls -1 "$CACHED_VENDOR_DIR"/*.whl 2>/dev/null | wc -l | tr -d ' ')

        # Check if hash matches
        if [ -f "$HASH_FILE" ]; then
            OLD_HASH=$(cat "$HASH_FILE")
            if [ "$REQUIREMENTS_HASH" = "$OLD_HASH" ] && [ "$cached_pkg_count" -gt 0 ]; then
                echo -e "${GREEN}Using cached vendor directory ($cached_pkg_count packages, requirements unchanged)${NC}"
                cp -r "$CACHED_VENDOR_DIR"/* "$VENDOR_DIR/"
                SKIP_DOWNLOAD=true
            else
                echo -e "${YELLOW}Requirements changed or cache incomplete, re-downloading...${NC}"
            fi
        else
            # No hash file, but has packages - use them but warn
            if [ "$cached_pkg_count" -gt 10 ]; then
                echo -e "${GREEN}Using cached vendor directory ($cached_pkg_count packages)${NC}"
                cp -r "$CACHED_VENDOR_DIR"/* "$VENDOR_DIR/"
                SKIP_DOWNLOAD=true
            fi
        fi
    fi
fi

if [ "$SKIP_DOWNLOAD" = false ] && [ -f "$PROJECT_DIR/requirements.txt" ]; then
    echo -e "${YELLOW}Downloading Python dependencies...${NC}"

    # Create a temporary requirements file excluding packages without wheels
    # psycopg2-binary causes segfault on some Linux systems (see Issue #38)
    # Users should install system package python3-psycopg2 instead
    # psycogreen only has source distributions (no wheels), handled separately below
    TEMP_REQ=$(mktemp)
    # Issue #3503: keep psycopg2-binary so offline installs can use a wheel
    # when a source build is impossible; psycogreen is a source dist and is
    # downloaded separately below.
    grep -v -e "psycogreen" "$PROJECT_DIR/requirements.txt" > "$TEMP_REQ" || true

    # Download dependencies
    # Note: --prefer-binary requires pip 20.3+, check version before using
    # Note: We target Python 3.10 minimum (Open ACE requires Python >= 3.10)
    PIP_CMD=""
    PIP_VERSION=""

    if command -v pip3 &>/dev/null; then
        PIP_CMD="pip3"
        # Extract major version number (e.g., "pip 23.3.1" -> 23)
        PIP_VERSION=$(pip3 --version 2>/dev/null | awk '{print $2}' | cut -d. -f1)
    elif command -v pip &>/dev/null; then
        PIP_CMD="pip"
        PIP_VERSION=$(pip --version 2>/dev/null | awk '{print $2}' | cut -d. -f1)
    fi

    if [ -n "$PIP_CMD" ]; then
        # Issue #3503: vendor the psycopg2 source distribution so offline
        # installs can build against the system libpq instead of a bundled one.
        PG_SDIST_REQ=$(mktemp)
        printf 'psycopg2>=2.9.12,<3\n' > "$PG_SDIST_REQ"
        $PIP_CMD download --no-binary=psycopg2 --no-deps -r "$PG_SDIST_REQ" \
            -d "$VENDOR_DIR" 2>/dev/null || \
            echo -e "${YELLOW}Warning: could not download psycopg2 sdist${NC}"
        rm -f "$PG_SDIST_REQ"

        # Download wheels for multiple Python versions to support all target versions.
        # pip install will automatically select the matching wheel during installation.
        # Note: This increases vendor directory size but ensures offline compatibility.

        # Supported Python versions (ABI tags)
        # Default covers all known stable versions; CI/CD can control via OPENACE_PYTHON_VERSIONS
        : "${OPENACE_PYTHON_VERSIONS:=3.10 3.11 3.12 3.13 3.14}"

        PYTHON_VERSIONS=($OPENACE_PYTHON_VERSIONS)

        ABI_TAGS=()
        for ver in "${PYTHON_VERSIONS[@]}"; do
            minor=$(echo "$ver" | cut -d. -f2)
            ABI_TAGS+=("cp3$minor")
        done

        echo -e "${GREEN}Building wheels for Python versions: ${PYTHON_VERSIONS[*]}${NC}"

        for i in "${!PYTHON_VERSIONS[@]}"; do
            py_ver="${PYTHON_VERSIONS[$i]}"
            abi="${ABI_TAGS[$i]}"

            echo -e "${YELLOW}Downloading wheels for Python ${py_ver} (${abi})...${NC}"

            # Try downloading with specific Python version and ABI
            # Use manylinux platform for broad Linux compatibility
            if [ -n "$PIP_VERSION" ] && [ "$PIP_VERSION" -ge 20 ]; then
                $PIP_CMD download -r "$TEMP_REQ" -d "$VENDOR_DIR" \
                    --python-version "$py_ver" \
                    --platform manylinux2014_x86_64 \
                    --platform manylinux_2_17_x86_64 \
                    --platform manylinux_2_28_x86_64 \
                    --platform manylinux2014_aarch64 \
                    --platform manylinux_2_17_aarch64 \
                    --implementation cp \
                    --abi "$abi" \
                    --only-binary=:all: \
                    --prefer-binary 2>/dev/null || \
                $PIP_CMD download -r "$TEMP_REQ" -d "$VENDOR_DIR" \
                    --python-version "$py_ver" \
                    --implementation cp \
                    --abi "$abi" \
                    --only-binary=:all: 2>/dev/null || \
                $PIP_CMD download -r "$TEMP_REQ" -d "$VENDOR_DIR" \
                    --python-version "$py_ver" \
                    --prefer-binary 2>/dev/null || \
                echo -e "${YELLOW}Warning: Could not download ${abi} wheels for some packages${NC}"
            else
                # Older pip: just try with python-version flag
                $PIP_CMD download -r "$TEMP_REQ" -d "$VENDOR_DIR" \
                    --python-version "$py_ver" \
                    --prefer-binary 2>/dev/null || \
                echo -e "${YELLOW}Warning: Could not download ${abi} wheels for some packages${NC}"
            fi

            # Issue #3503: psycopg2-binary wheels for every supported ABI.
            # Without this, offline installs under Python 3.13/3.14 have no
            # driver when a source build is not possible.
            PG_WHEEL_REQ=$(mktemp)
            printf 'psycopg2-binary>=2.9.12,<3\n' > "$PG_WHEEL_REQ"
            $PIP_CMD download -r "$PG_WHEEL_REQ" -d "$VENDOR_DIR" \
                --python-version "$py_ver" \
                --platform manylinux2014_x86_64 \
                --platform manylinux_2_17_x86_64 \
                --platform manylinux_2_28_x86_64 \
                --platform manylinux2014_aarch64 \
                --platform manylinux_2_17_aarch64 \
                --implementation cp \
                --abi "$abi" \
                --only-binary=:all: 2>/dev/null || \
            $PIP_CMD download -r "$PG_WHEEL_REQ" -d "$VENDOR_DIR" \
                --python-version "$py_ver" \
                --implementation cp \
                --abi "$abi" \
                --only-binary=:all: 2>/dev/null || \
                echo -e "${YELLOW}Warning: Could not download ${abi} psycopg2-binary wheel${NC}"
            rm -f "$PG_WHEEL_REQ"
        done

        # Final pass: download pure Python wheels (py3-none-any) and any missing packages.
        # These wheels are architecture-independent and work across all supported Python versions.
        # pip will skip already-downloaded files, so this only adds missing items.
        echo -e "${YELLOW}Downloading pure Python wheels...${NC}"
        $PIP_CMD download -r "$TEMP_REQ" -d "$VENDOR_DIR" \
            --prefer-binary 2>/dev/null || true
    else
        echo -e "${YELLOW}Warning: pip/pip3 not found. Install will require network.${NC}"
    fi

    rm -f "$TEMP_REQ"

    # Download psycogreen separately (only has source dist, no wheels)
    if [ -n "$PIP_CMD" ]; then
        echo -e "${YELLOW}Downloading psycogreen (source distribution)...${NC}"
        $PIP_CMD download psycogreen -d "$VENDOR_DIR" --prefer-binary 2>/dev/null || \
            $PIP_CMD download psycogreen -d "$VENDOR_DIR" || \
            echo -e "${YELLOW}Warning: Failed to download psycogreen. Install will require network.${NC}"
    fi

    # Download build tools needed for source distributions (psycogreen etc.)
    # These are required at install time for offline builds of source packages
    if [ -n "$PIP_CMD" ]; then
        echo -e "${YELLOW}Downloading build tools (setuptools, wheel)...${NC}"
        $PIP_CMD download setuptools wheel -d "$VENDOR_DIR" \
            --only-binary=:all: 2>/dev/null || \
            $PIP_CMD download setuptools wheel -d "$VENDOR_DIR" 2>/dev/null || \
            echo -e "${YELLOW}Warning: Failed to download build tools.${NC}"
    fi

    # Count downloaded packages
    pkg_count=$(ls -1 "$VENDOR_DIR"/*.whl 2>/dev/null | wc -l | tr -d ' ')
    echo "  [OK] Downloaded $pkg_count packages to vendor/"
    echo -e "${YELLOW}Note: psycopg2 sdist and binary wheels are vendored; the installer selects the driver for the service interpreter.${NC}"

    # Cache the vendor directory for future use
    echo -e "${YELLOW}Caching vendor directory for future packages...${NC}"
    mkdir -p "$CACHED_VENDOR_DIR"
    cp -r "$VENDOR_DIR"/* "$CACHED_VENDOR_DIR/"

    # Save requirements hash
    echo "$REQUIREMENTS_HASH" > "$HASH_FILE"
elif [ ! -f "$PROJECT_DIR/requirements.txt" ]; then
    echo -e "${YELLOW}Warning: requirements.txt not found${NC}"
fi

# Copy included items
for item in "${INCLUDE_ITEMS[@]}"; do
    src="$PROJECT_DIR/$item"
    if [ -e "$src" ]; then
        if [ -d "$src" ]; then
            cp -r "$src" "$PACKAGE_DIR/"
        else
            cp "$src" "$PACKAGE_DIR/"
        fi
        echo "  [OK] Included: $item"
    else
        echo -e "  ${YELLOW}[WARN] Not found: $item${NC}"
    fi
done


# Write VERSION file with git commit info (for deployed environments without .git)
VERSION_FILE_CONTENT=$(get_git_version_for_file)
echo "$VERSION_FILE_CONTENT" > "$PACKAGE_DIR/VERSION"
echo "  [OK] Updated: VERSION ($VERSION_FILE_CONTENT)"

# Clean up unnecessary files in scripts directory
echo ""
echo -e "${YELLOW}Cleaning up scripts directory...${NC}"
cd "$PACKAGE_DIR/scripts"
for pattern in "${SCRIPT_EXCLUDES[@]}"; do
    find . -name "$pattern" -type f -delete 2>/dev/null || true
    find . -name "$pattern" -type d -exec rm -rf {} + 2>/dev/null || true
done
cd "$PROJECT_DIR"

# Clean up unnecessary files in static directory (node_modules, etc.)
echo -e "${YELLOW}Cleaning up static directory...${NC}"
cd "$PACKAGE_DIR/static"
for pattern in "${STATIC_EXCLUDES[@]}"; do
    find . -name "$pattern" -type d -exec rm -rf {} + 2>/dev/null || true
    find . -name "$pattern" -type f -delete 2>/dev/null || true
done
cd "$PROJECT_DIR"

# Create logs directory (empty)
mkdir -p "$PACKAGE_DIR/logs"
echo "  [OK] Created: logs/"

# Remove macOS extended attributes and AppleDouble files
echo -e "${YELLOW}Removing macOS metadata files...${NC}"
find "$PACKAGE_DIR" -name "._*" -type f -delete 2>/dev/null || true
# Remove extended attributes recursively (macOS only)
if command -v xattr &>/dev/null; then
    xattr -cr "$PACKAGE_DIR" 2>/dev/null || true
fi

# Create the archive
echo ""
echo -e "${YELLOW}Creating archive...${NC}"
cd "$TEMP_DIR"
# Use COPYFILE_DISABLE=1 and --no-xattrs to prevent macOS extended attributes
COPYFILE_DISABLE=1 tar --no-xattrs -czf "$DIST_DIR/$ARCHIVE_NAME" "$PACKAGE_NAME" 2>/dev/null || \
    COPYFILE_DISABLE=1 tar -czf "$DIST_DIR/$ARCHIVE_NAME" "$PACKAGE_NAME"
cd "$PROJECT_DIR"

# Clean up temp directory
rm -rf "$TEMP_DIR"

# Calculate checksum
CHECKSUM=$(sha256sum "$DIST_DIR/$ARCHIVE_NAME" 2>/dev/null | cut -d' ' -f1 || shasum -a 256 "$DIST_DIR/$ARCHIVE_NAME" | cut -d' ' -f1)

echo ""
echo -e "${GREEN}========================================${NC}"
echo -e "${GREEN}  Package Created Successfully!${NC}"
echo -e "${GREEN}========================================${NC}"
echo ""
echo "Package: $DIST_DIR/$ARCHIVE_NAME"
echo "Size:    $(du -h "$DIST_DIR/$ARCHIVE_NAME" | cut -f1)"
echo "SHA256:  $CHECKSUM"
echo ""
echo "To install, run:"
echo "  tar -xzf $ARCHIVE_NAME"
echo "  cd $PACKAGE_NAME"
echo ""
echo "  # Interactive installation (prompts for configuration):"
echo "  ./scripts/install-central/package-method/install.sh"
echo ""
echo "  # Or with config file (non-interactive):"
echo "  ./scripts/install-central/package-method/install.sh --config <config-file>"
echo ""
