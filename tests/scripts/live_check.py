import requests

BASE = "https://makk.onrender.com"


def check(path, name):
    response = requests.get(BASE + path, timeout=60)
    print(f"{name}: {response.status_code}")
    assert response.status_code < 400, f"{name} failed"


def main():
    check("/", "Home")
    check("/pricing", "Pricing")
    check("/login", "Login page")
    check("/signup", "Signup page")
    print("All checks passed")


if __name__ == "__main__":
    main()
