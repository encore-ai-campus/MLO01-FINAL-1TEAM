"""중복 키·비문자열 키를 거부하는 엄격한 YAML 로더(설정·정책 공용)."""
import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode


class UniqueKeyLoader(yaml.SafeLoader):
    """An operator mapping must specify each key exactly once."""

    def construct_mapping(self, node, deep=False):
        if isinstance(node, MappingNode):
            self.flatten_mapping(node)
            keys = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, str):
                    raise ConstructorError("while loading operator YAML", node.start_mark,
                                           "mapping keys must be strings", key_node.start_mark)
                if key in keys:
                    raise ConstructorError("while loading operator YAML", node.start_mark,
                                           "duplicate mapping key", key_node.start_mark)
                keys.add(key)
        return super().construct_mapping(node, deep=deep)
