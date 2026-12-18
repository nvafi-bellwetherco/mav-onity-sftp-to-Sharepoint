import pytest

from sync.filters import encode_name, find_collisions, ineligible_reason, is_eligible, sanitize_name

P = "sftpfileuser1/"


@pytest.mark.parametrize("key,size,ok", [
    (P + "LDF_MAV_X_D_01012026.txt", 10, True),
    (P + "a.txt.filepart", 10, False),
    (P + "a.FILEPART", 10, False),
    (P + "a.tmp", 10, False),
    (P + "a.PART", 10, False),
    (P + "zero.txt", 0, False),
    (P, 0, False),
    (P + "dir/", 5, False),
    (P + "dataload/file.txt", 5, False),
    ("other/file.txt", 5, False),
    (P + "...", 5, False),
])
def test_eligibility(key, size, ok):
    assert is_eligible(key, size, P) is ok


def test_reasons():
    assert ineligible_reason(P + "x/y", 1, P) == "nested"
    assert ineligible_reason(P + "x.filepart", 1, P) == "temporary_file"
    assert ineligible_reason(P + "x", 0, P) == "zero_byte"


def test_sanitize():
    assert sanitize_name('a"b*c:d<e>f?g/h\\i|j#k%l.txt') == "a_b_c_d_e_f_g_h_i_j_k_l.txt"
    assert sanitize_name("  name.txt. . ") == "name.txt"
    assert sanitize_name("ctl\x01.txt") == "ctl_.txt"


def test_encode():
    assert encode_name("my file&x+y.txt") == "my%20file%26x%2By.txt"


def test_collisions_case_and_sanitised():
    names = {"k1": "A_B.txt", "k2": "a:b.TXT", "k3": "other.txt", "k4": "x.txt"}
    assert find_collisions(names) == [["k1", "k2"]]
    assert find_collisions({"k3": "other.txt"}) == []
