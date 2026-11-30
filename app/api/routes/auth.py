from fastapi import APIRouter

router = APIRouter(prefix="/auth")

@router.get("/google")
def google():
    pass

@router.get("/google/callback")
def google_callback():
    pass

@router.post("/refresh")
def refresh():
    pass

@router.post("/logout")
def logout():
    pass

@router.post("/consent")
def consent():
    pass

@router.get("/me")
def info():
    pass
