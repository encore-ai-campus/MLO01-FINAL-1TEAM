"""팩 자료는 회사에만 건넴: 팩을 쓰는 한 곳이 git 저장소 안을 거부함."""
import pytest
from pack_writer import new_folder


@pytest.mark.parametrize("marker", ["폴더", "파일"])  # 저장소, 그리고 worktree 의 `.git`
def test_a_pack_is_never_written_inside_a_repository(tmp_path, marker):
    repository = tmp_path / "repo"
    repository.mkdir()
    (repository / ".git").mkdir() if marker == "폴더" else (repository / ".git").write_text("gitdir: /elsewhere\n")
    (tmp_path / "link").symlink_to(repository)
    for folder in (repository / "pack", repository / "data/new/pack", tmp_path / "link/pack"):
        with pytest.raises(SystemExit, match="팩은 저장소 밖에 만듭니다"):
            new_folder(folder)
    assert [p.name for p in repository.iterdir()] == [".git"]
    new_folder(tmp_path / "out/pack")
    assert (tmp_path / "out/pack").is_dir()
