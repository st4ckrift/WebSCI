with open("README.md", "r") as f:
    r = f.read()
if "python main.py verify" not in r:
    r = r + "\n\n### Database Maintenance\n\nRun index verifications:\n```powershell\npython main.py verify\n```\n\nRepair missing indices:\n```powershell\npython main.py repair\n```\n\nVacuum data:\n```powershell\npython main.py vacuum\n```\n"
with open("README.md", "w") as f:
    f.write(r)
