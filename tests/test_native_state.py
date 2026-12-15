"""Native state guarantees which differ from Unix mode bits and open-file rename semantics."""
import os
from pathlib import Path

import pytest

from freehand.runtime import auth


@pytest.mark.skipif(os.name != "nt", reason="Windows file ACLs")
def test_home_and_new_state_inherit_private_permissions(isolated_home):
    import win32security as sec

    # Stand in for a Freehand home created by an older Windows release.
    isolated_home.mkdir(exist_ok=True)
    broad = sec.ConvertStringSecurityDescriptorToSecurityDescriptor("D:P(A;OICI;FA;;;WD)", 1)
    sec.SetNamedSecurityInfo(str(isolated_home), sec.SE_FILE_OBJECT,
                             sec.DACL_SECURITY_INFORMATION | sec.PROTECTED_DACL_SECURITY_INFORMATION,
                             None, None, broad.GetSecurityDescriptorDacl(), None)
    auth._PRIVATE_HOMES.discard(str(isolated_home))
    assert auth.home() == isolated_home
    child = Path(isolated_home, "probe")
    child.touch()
    for path in (isolated_home, child):
        sd = sec.GetNamedSecurityInfo(str(path), sec.SE_FILE_OBJECT, sec.DACL_SECURITY_INFORMATION)
        acl = sd.GetSecurityDescriptorDacl()
        allowed = {sec.ConvertSidToStringSid(acl.GetAce(i)[2]) for i in range(acl.GetAceCount())}
        assert allowed == {"S-1-3-4", "S-1-5-18", "S-1-5-32-544"}  # owner rights, SYSTEM, administrators
