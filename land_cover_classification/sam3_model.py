"""仅由统一运行环境子进程加载的 SAM3 图像接口。"""
import gzip
import hashlib
import json
from pathlib import Path
import re

import torch
from torch.nn import functional as F
from transformers import CLIPTokenizer, Sam3Model, Sam3TrackerModel
from transformers.initialization import no_init_weights

from sam3_common import PromptMismatch


def _tokenizer(path):
    """按 CLIP 字节顺序从离线 BPE 构造 49408 项词表。"""
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != '924691ac288e54409236115652ad4aa250f48203de50a9e4722a6ecd48d6804a':
        raise ValueError('CLIP 词表校验失败')
    lines = gzip.decompress(data).decode('utf8').splitlines()
    merges = [tuple(line.split()) for line in lines[1:48895]]
    visible = [*range(33, 127), *range(161, 173), *range(174, 256)]
    chars = list(map(chr, visible + list(range(256, 512 - len(visible)))))
    vocab = chars + [s + '</w>' for s in chars] + [''.join(pair) for pair in merges]
    vocab.extend(['<|startoftext|>', '<|endoftext|>'])
    return CLIPTokenizer(vocab={s: i for i, s in enumerate(vocab)}, merges=merges, model_max_length=32)


def _convert(raw):
    """仅映射图像分支，视频记忆参数不参与。映射来源见试验文档。"""
    names = json.loads(Path(__file__).with_name('sam3_keys.json').read_text('utf8'))
    state = {}
    for key, value in raw.items():
        target = names.get(key)
        if target is None:
            index = re.search(r'\.(\d+)\.', key)
            if not index:
                continue
            pattern = key[:index.start(1)] + '{}' + key[index.end(1):]
            if pattern not in names:
                continue
            target = names[pattern].format(index[1])
        if target.endswith('.embeddings.position_embeddings'):
            value = value[:, 1:]
        elif target == 'pcs.text_encoder.text_projection.weight':
            value = value.T
        if '.qkv.' in target or '.in_proj_' in target:
            for part, tensor in zip('qkv', value.chunk(3)):
                name = target.replace('.qkv.', '.in_proj_').replace('.in_proj_', f'.{part}_proj.')
                state[name] = tensor
        else:
            state[target] = value
    state['pvs.shared_image_embedding.positional_embedding'] = state[
        'pvs.prompt_encoder.shared_embedding.positional_embedding']
    state['pvs.prompt_encoder.point_embed.weight'] = torch.cat(
        [state.pop(f'pvs.prompt_encoder.point_embed.{i}.weight') for i in range(4)])
    return state


class Model:
    def __init__(self, weights, resources, device=None):
        self.device = device or ('cuda' if torch.cuda.is_available() else 'cpu')
        torch.set_num_threads(min(4, torch.get_num_threads()))
        self.tokenizer = _tokenizer(resources / 'clip.gz')
        state = _convert(torch.load(weights, weights_only=True, mmap=True, map_location='cpu'))
        # 两个分支随后都会严格加载完整权重，无需先为大矩阵生成随机数。
        # 保留 CPU 构造，确保未包含在权重中的旋转位置编码也有真实数据。
        with no_init_weights():
            self.pcs = Sam3Model(Sam3Model.config_class())
            self.pvs = Sam3TrackerModel(Sam3TrackerModel.config_class())
        self.pvs.vision_encoder.backbone = self.pcs.vision_encoder.backbone
        for prefix, model in [('pcs.', self.pcs), ('pvs.', self.pvs)]:
            params = {}
            for key in model.state_dict():
                source = ('pcs.' if key.startswith('vision_encoder.backbone.') else prefix) + key
                if source not in state:
                    raise ValueError('缺少 SAM3 权重 ' + source)
                params[key] = state[source]
            model.load_state_dict(params, strict=True)
            model.eval()
        self.pcs.to(self.device)
        self.pvs.to(self.device)

    def _pixels(self, rgb):
        image = torch.as_tensor(rgb.copy(), device=self.device).permute(2, 0, 1)[None].float()
        return F.interpolate(image / 127.5 - 1, (1008, 1008), mode='bilinear',
                             align_corners=False, antialias=True)

    @torch.inference_mode()
    def encode(self, rgb):
        return self.pcs.vision_encoder(self._pixels(rgb))

    @torch.inference_mode()
    def prompts(self, text, examples):
        """在各自源窗口编码正反例，复用带上下文的特征和有效位。"""
        tokens = self.tokenizer(text or 'visual', padding='max_length', truncation=True,
                                max_length=32, return_tensors='pt').to(self.device)
        masks = [tokens.attention_mask.bool()]
        features = [self.pcs.get_text_features(input_ids=tokens.input_ids,
                                                attention_mask=masks[0]).pooler_output]
        for rgb, boxes, labels in examples:
            vision = self.encode(rgb)
            cxcywh = [[(x+r)/2, (y+b)/2, r-x, b-y] for x, y, r, b in boxes]
            geometry = self.pcs.geometry_encoder(
                box_embeddings=torch.tensor([cxcywh], device=self.device, dtype=torch.float32),
                box_labels=torch.tensor([labels], device=self.device, dtype=torch.long),
                box_mask=torch.ones((1, len(labels)), dtype=torch.bool, device=self.device),
                img_feats=vision.fpn_hidden_states[:-1],
                img_pos_embeds=vision.fpn_position_encoding[:-1])
            features.append(geometry.last_hidden_state)
            masks.append(geometry.attention_mask)
        return torch.cat(features, 1), torch.cat(masks, 1)

    @torch.inference_mode()
    def detect(self, vision, prompt, shape, threshold):
        # 文字和视觉提示已经合并。沿用 SAM3 的最终层评分，空窗口跳过掩膜解码。
        features = vision.fpn_hidden_states[:-1]
        text, valid = prompt
        encoded = self.pcs.detr_encoder(
            vision_features=[features[-1]], vision_pos_embeds=[vision.fpn_position_encoding[-2]],
            text_features=text, text_mask=valid)
        decoded = self.pcs.detr_decoder(
            vision_features=encoded.last_hidden_state, vision_pos_encoding=encoded.pos_embeds_flattened,
            text_features=encoded.text_features, text_mask=valid, spatial_shapes=encoded.spatial_shapes)
        queries = decoded.intermediate_hidden_states
        logits = self.pcs.dot_product_scoring(
            decoder_hidden_states=queries, text_features=encoded.text_features, text_mask=valid)[-1].squeeze(-1)
        scores = (logits.sigmoid() * decoded.presence_logits[-1].sigmoid())[0]
        indices = (scores >= threshold).nonzero().flatten()
        if not indices.numel():
            return
        selected = scores.index_select(0, indices).tolist()
        # 保持完整查询维度和原始顺序，避免改变矩阵计算精度。只分批放大入选掩膜。
        output = self.pcs.mask_decoder(
            decoder_queries=queries[-1], backbone_features=list(features),
            encoder_hidden_states=encoded.last_hidden_state, prompt_features=text, prompt_mask=valid)
        for start in range(0, len(selected), 8):
            batch = indices[start:start+8]
            logits = output.pred_masks[0].index_select(0, batch)[:, None]
            masks = F.interpolate(logits.sigmoid(), shape, mode='bilinear', align_corners=False)
            pixels = (masks[:, 0] > 0.5).cpu().numpy()
            yield from zip(pixels, selected[start:start+8])

    @torch.inference_mode()
    def encode_refine(self, rgb):
        """仅在活动裁剪区变化时调用交互分支的图像编码器。"""
        return self.pvs.get_image_embeddings(self._pixels(rgb))

    @torch.inference_mode()
    def refine(self, embeddings, shape, points, box):
        args = {}
        if points:
            args['input_points'] = torch.tensor([[[p[:2] for p in points]]],
                                                 device=self.device, dtype=torch.float32) * 1008
            args['input_labels'] = torch.tensor([[[int(p[2]) for p in points]]], device=self.device)
        if box:
            args['input_boxes'] = torch.tensor([[box]], device=self.device, dtype=torch.float32) * 1008
        out = self.pvs(image_embeddings=embeddings, **args)
        masks = F.interpolate(out.pred_masks[0], shape, mode='bilinear', align_corners=False)[0]
        h, w = shape
        for i in out.iou_scores[0, 0].argsort(descending=True).tolist():
            mask = (masks[i] > 0).cpu().numpy()
            if all(bool(mask[min(int(y*h), h-1), min(int(x*w), w-1)]) == bool(label)
                   for x, y, label in points):
                return mask, float(out.iou_scores[0, 0, i])
        raise PromptMismatch('没有满足正负点的掩膜，请撤销冲突点或在目标内部补点。')
